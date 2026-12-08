"""The `dhan-order-update` task: hold the stream open while the mirror is on.

Started once at boot and kept running; it CONNECTS only while
`nse-dhan-mirror` is enabled and credentials exist, and drops the connection
within a few seconds of the strategy being switched off -- off means off
(root CLAUDE.md section 3a). Nothing here is on the tick path.

On every (re)connect it reads today's trade book ONCE (decision D1) and feeds
it through the same engine, so a fill made while this process was not
listening is still accounted for: an exit is copied, an entry is journalled
MISSED. Trades stamped at or after the moment of connecting are left to the
stream, so a fill racing the connection is not mistaken for a late one.

Every fill -- from the stream or the trade book -- goes through one lock, one
at a time, each in its own session. The engine de-duplicates on the Dhan order
number's cumulative traded quantity, so the two sources cannot double-copy.

Process-scoped status (connected since, last message, reconnects) lives in
memory and resets on restart; the journal is the durable record.
"""
import asyncio
import random
from datetime import date, timezone
from typing import Any, Dict, Optional

from src import config_utils
from src.core.time_utils import ist_today, to_ist, utc_now
from src.logging_config import get_logger
from src.market.services import dhan_order_update_client as client
from src.mirror.database.db_models.mirror_models import (
    SOURCE_STREAM,
    SOURCE_TRADE_BOOK,
    SOURCE_TRADE_POLL,
)
from src.mirror.services import order_update_parser as parser

logger = get_logger("mirror.stream")

TASK_NAME = "dhan-order-update"
STRATEGY_KEY = "nse-dhan-mirror"
IDLE_RECHECK_SECONDS = 5.0
BACKOFF_INITIAL = 1.0
BACKOFF_MAX = 30.0
EXPIRY_CHECK_SECONDS = 60.0
DEFAULT_POLL_SECONDS = 10.0


def task_enabled() -> bool:
    return config_utils.get_property_value_boolean("mirror.stream_task_enabled", True)


def _unique_trades(rows):
    """One row per exchange trade, whichever read it came from."""
    seen, unique = set(), []
    for row in rows:
        key = (str(row.get("orderId") or ""), str(row.get("exchangeTradeId") or ""),
               str(row.get("exchangeTime") or ""), str(row.get("tradedQuantity") or ""),
               str(row.get("tradedPrice") or ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(row)
    return unique


def _iso(value) -> Optional[str]:
    return to_ist(value).isoformat() if value is not None else None


class MirrorStream:
    def __init__(self, url: Optional[str] = None, trade_book_url: Optional[str] = None):
        self._url = url
        self._trade_book_url = trade_book_url
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._lock = asyncio.Lock()
        self.state = "IDLE"
        self.detail: Optional[str] = None
        self.connected_since = None
        self.last_message_at = None
        self.messages = 0
        self.fills_handled = 0
        self.reconnects = 0
        self.last_reconcile_at = None
        self.last_reconcile: Optional[str] = None
        self.last_error: Optional[str] = None
        self.token_reconnects = 0
        self.last_master_refresh: Optional[str] = None
        self.polls = 0
        self.poll_errors = 0
        self.last_poll_at = None
        self.last_poll_error: Optional[str] = None

    # --- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if not task_enabled():
            logger.info("Mirror stream task disabled by mirror.stream_task_enabled")
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name=TASK_NAME)
        logger.info("Mirror stream task started; it connects only while %s is enabled", STRATEGY_KEY)

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self._set("STOPPED")

    def _set(self, state: str, detail: Optional[str] = None) -> None:
        if (state, detail) != (self.state, self.detail):
            logger.info("Mirror stream -> %s%s", state, f" ({detail})" if detail else "")
        self.state, self.detail = state, detail

    @staticmethod
    def wanted() -> bool:
        from src.strategies.services.strategy_registry import get_strategy_registry

        return get_strategy_registry().is_enabled(STRATEGY_KEY)

    # --- the loop -------------------------------------------------------------
    async def _run(self) -> None:
        backoff = BACKOFF_INITIAL
        while not self._stopping:
            if not self.wanted():
                self._set("IDLE", "strategy is off")
                await asyncio.sleep(IDLE_RECHECK_SECONDS)
                continue
            if config_utils.get_property_value_boolean("market_feed.synthetic_feed", False):
                self._set("IDLE", "synthetic feed: copies need real prices")
                await asyncio.sleep(IDLE_RECHECK_SECONDS)
                continue
            if not client.has_credentials():
                self._set("IDLE", "no Dhan credentials")
                await asyncio.sleep(IDLE_RECHECK_SECONDS)
                continue
            try:
                await self._connected_session()
                backoff = BACKOFF_INITIAL
            except asyncio.CancelledError:
                raise
            except client.OrderUpdateAuthError as error:
                self.last_error = str(error)
                self._set("AUTH_REFUSED", str(error))
                backoff = BACKOFF_MAX
            except Exception as error:  # noqa: BLE001 - reconnect on anything
                self.last_error = f"{type(error).__name__}"
                self._set("RECONNECTING", type(error).__name__)
                logger.warning("Mirror stream lost (%s); reconnect #%s in %.0fs",
                               type(error).__name__, self.reconnects + 1, backoff)
            self.connected_since = None
            if self._stopping:
                break
            if not self.wanted():
                continue
            await asyncio.sleep(backoff * (0.8 + 0.4 * random.random()))
            backoff = min(backoff * 2, BACKOFF_MAX)
            self.reconnects += 1

    async def _connected_session(self) -> None:
        """One connection: consume until it closes or the strategy goes off."""
        self._set("CONNECTING")
        connected_at = utc_now()
        # THE TOKEN IT LOGGED IN WITH. Dhan does NOT close this socket when that
        # token is revoked -- and the app renews (rotates) it every day. From
        # 2026-11-30 12:54 to 2026-12-07 the socket stayed "connected" on a dead
        # login and delivered nothing while Zen traded. So the session ends
        # itself the moment the configured token changes, and the reconnect logs
        # in with the new one and catches up from the trade history.
        logged_in_with = client.token_fingerprint()

        async def consume() -> None:
            stream = client.stream_messages(self._url) if self._url else client.stream_messages()
            async for payload in stream:
                self.last_message_at = utc_now()
                self.messages += 1
                # Every frame is logged: order events are rare, and "did Dhan
                # send ANYTHING?" was unanswerable when Zen's fills of 7-8 Dec
                # never arrived on a socket that showed CONNECTED throughout.
                # No client id, no token -- only what the frame says happened.
                data = payload.get("Data") if isinstance(payload.get("Data"), dict) else {}
                logger.info("Order stream frame #%s: type=%s order=%s status=%s traded=%s source=%s",
                            self.messages, payload.get("Type"), data.get("OrderNo"), data.get("Status"),
                            data.get("TradedQty"), data.get("Source"))
                state = parser.from_stream(payload)
                if state is not None:
                    await self._handle(state, SOURCE_STREAM)
            raise ConnectionError("Dhan closed the order update stream")

        consumer = asyncio.create_task(consume(), name=f"{TASK_NAME}-read")
        try:
            # The socket is open once the first await inside returns without
            # error; give it a moment, then mark connected and catch up.
            await asyncio.sleep(0.5)
            if consumer.done():
                consumer.result()
            self.connected_since = connected_at
            self._set("CONNECTED")
            await self.ensure_instruments()
            await self.reconcile(cutoff=connected_at)
            await self.expire_tracked()
            last_expiry_check = asyncio.get_running_loop().time()
            last_poll = asyncio.get_running_loop().time()
            while not consumer.done():
                if asyncio.get_running_loop().time() - last_expiry_check >= EXPIRY_CHECK_SECONDS:
                    last_expiry_check = asyncio.get_running_loop().time()
                    await self.expire_tracked()
                if asyncio.get_running_loop().time() - last_poll >= self.poll_seconds():
                    last_poll = asyncio.get_running_loop().time()
                    await self.poll()
                if self._stopping or not self.wanted():
                    self._set("IDLE", "strategy switched off")
                    return
                if client.token_fingerprint() != logged_in_with:
                    logger.info("Dhan token renewed; reconnecting the order stream with the new one")
                    self.token_reconnects += 1
                    return
                await asyncio.sleep(IDLE_RECHECK_SECONDS / 5)
            consumer.result()
        finally:
            if not consumer.done():
                consumer.cancel()
                try:
                    await consumer
                except (asyncio.CancelledError, Exception):
                    pass

    # --- the work -------------------------------------------------------------
    async def _handle(self, state: parser.OrderFillState, source: str) -> int:
        from src.database.session import session_scope
        from src.mirror.services.mirror_engine import MirrorEngine

        async with self._lock:
            try:
                async with session_scope() as session:
                    fills = await MirrorEngine(session).apply(state, source)
            except Exception:  # noqa: BLE001 - one bad message must not end the stream
                logger.exception("Mirror could not handle Dhan order %s", state.order_no)
                return 0
        if fills:
            self.fills_handled += 1
            logger.info("Mirror handled Dhan order %s (%s): %s", state.order_no, source,
                        ", ".join(f"{f.leg} {f.outcome}" for f in fills))
        return len(fills)

    async def expire_tracked(self) -> int:
        """Settle his expired contracts (MirrorEngine.expire_tracked)."""
        from src.core.time_utils import ist_now
        from src.database.session import session_scope
        from src.mirror.services.mirror_engine import MirrorEngine

        async with self._lock:
            try:
                async with session_scope() as session:
                    settled = await MirrorEngine(session).expire_tracked(ist_now())
            except Exception:  # noqa: BLE001 - retried on the next pass
                logger.exception("Mirror could not settle expired contracts")
                return 0
        for fill in settled:
            logger.info("Mirror settled his expired %s: %s", fill.trading_symbol, fill.reason)
        return len(settled)

    async def tracking_since(self) -> Optional[date]:
        """The IST date the mirror was switched on: what it is responsible for.

        Read off the STRATEGY toggle row's last write. Switching it off and on
        again moves this forward, which is decision D2 -- the mirror is started
        flat and owns what happens from then on.
        """
        from src.database.session import session_scope
        from src.strategies.database.db_operations.feature_toggle_repository import (
            FeatureToggleRepository,
        )

        async with session_scope() as session:
            audit = await FeatureToggleRepository(session).audit_for("STRATEGY", [STRATEGY_KEY])
        written = (audit.get(STRATEGY_KEY) or {}).get("updated_at")
        return to_ist(written).date() if written is not None else None

    async def ensure_instruments(self) -> None:
        """Refresh the instrument master when it holds no near NIFTY option.

        Without the contract's row a fill cannot be copied or even tracked, and
        nothing else refreshes the master on its own -- the live database's was
        last refreshed on 2026-09-23 and held no NSE F&O row at all. Checked on
        every (re)connect, which the daily token renewal makes at least daily;
        the master refresh itself skips the download when its cached file is
        younger than `instrument_master_max_age_hours`.
        """
        from src.database.session import session_scope
        from src.instruments.database.db_operations.instrument_repository import (
            InstrumentRepository,
        )

        try:
            async with session_scope() as session:
                repo = InstrumentRepository(session)
                if await repo.has_active_options("NIFTY", ist_today(), within_days=7):
                    return
                from src.instruments.services.instrument_master_service import (
                    InstrumentMasterService,
                )

                result = await InstrumentMasterService(repo).refresh()
                await session.commit()
            from src.market.services.feed_manager import get_feed_manager

            await get_feed_manager().resync()
            self.last_master_refresh = f"{utc_now().isoformat()}: {result.as_dict().get('rowsMatched')} rows"
            logger.info("Mirror refreshed the instrument master: no NIFTY option expiring within 7 days was known")
        except Exception as error:  # noqa: BLE001 - reported, the stream still runs
            self.last_master_refresh = f"failed ({type(error).__name__})"
            logger.exception("Mirror could not refresh the instrument master")

    async def reconcile(self, cutoff=None) -> Dict[str, Any]:
        """Every fill since the mirror was switched on, through the engine.

        The Trade History from `tracking_since` to today, plus today's trade
        book (history may lag the current session). One exchange trade can
        appear in both, so rows are de-duplicated on the exchange's trade id
        before they are folded into per-order totals. The engine's own
        per-order memory makes re-reading the same history free.
        """
        since = await self.tracking_since()
        try:
            rows = (await client.fetch_todays_fills(self._trade_book_url)
                    if self._trade_book_url else await client.fetch_todays_fills())
            if since is not None and since < ist_today():
                history = (await client.fetch_fills_between(since, ist_today(), self._trade_book_url)
                           if self._trade_book_url else await client.fetch_fills_between(since, ist_today()))
                rows = _unique_trades(history + rows)
        except (client.OrderUpdateAuthError, client.OrderUpdateUnavailable) as error:
            self.last_reconcile_at = utc_now()
            self.last_reconcile = f"Could not read the trade book: {error}"
            logger.warning("Mirror catch-up skipped: %s", error)
            return {"ok": False, "detail": str(error)}
        states = parser.from_trade_book(rows)
        if cutoff is not None:
            boundary = cutoff.replace(tzinfo=timezone.utc)
            states = [s for s in states if s.his_time_ist is None or s.his_time_ist < boundary]
        handled = 0
        for state in states:
            handled += 1 if await self._handle(state, SOURCE_TRADE_BOOK) else 0
        self.last_reconcile_at = utc_now()
        self.last_reconcile = (f"{len(rows)} trade(s) since {since or 'today'}, "
                               f"{len(states)} order(s) checked, {handled} new to the mirror.")
        return {"ok": True, "detail": self.last_reconcile}

    @staticmethod
    def poll_seconds() -> float:
        from src.strategies.services.strategy_registry import get_strategy_registry

        definition = get_strategy_registry().get(STRATEGY_KEY)
        value = definition.module_section("mirror").get("poll_seconds") if definition else None
        return float(value) if value else DEFAULT_POLL_SECONDS

    @staticmethod
    def market_open() -> bool:
        from src.strategies.services.market_clock import is_market_open
        from src.strategies.services.strategy_registry import get_strategy_registry

        definition = get_strategy_registry().get(STRATEGY_KEY)
        return definition is not None and is_market_open(definition)

    async def poll(self) -> int:
        """Today's trade book, read while the market is open: the stream's backstop.

        On 7 and 8 Dec the order-update socket stayed CONNECTED through Zen's
        exits and next entries and delivered none of them; they surfaced an
        hour later, in the catch-up after the socket happened to drop, too late
        to copy. The trade book had them all along. So it is read every
        `mirror.poll_seconds` during the session, and an entry found inside
        `mirror.copy_window_seconds` of his fill is copied (the engine decides).
        The engine de-duplicates per order, so the poll and the stream cannot
        copy the same fill twice, whichever sees it first.
        """
        if not self.market_open():
            return 0
        try:
            rows = (await client.fetch_todays_fills(self._trade_book_url)
                    if self._trade_book_url else await client.fetch_todays_fills())
        except (client.OrderUpdateAuthError, client.OrderUpdateUnavailable) as error:
            self.poll_errors += 1
            detail = str(error)
            if detail != self.last_poll_error:
                logger.warning("Mirror trade-book poll failed: %s", detail)
            self.last_poll_error = detail
            return 0
        if self.last_poll_error is not None:
            logger.info("Mirror trade-book poll working again")
        self.last_poll_error = None
        self.polls += 1
        self.last_poll_at = utc_now()
        handled = 0
        for state in parser.from_trade_book(rows):
            handled += 1 if await self._handle(state, SOURCE_TRADE_POLL) else 0
        return handled

    def status(self) -> Dict[str, Any]:
        return {
            "taskEnabled": task_enabled(),
            "running": self._task is not None and not self._task.done(),
            "state": self.state,
            "detail": self.detail,
            "connectedSince": _iso(self.connected_since),
            "lastMessageAt": _iso(self.last_message_at),
            "messages": self.messages,
            "fillsHandled": self.fills_handled,
            "reconnects": self.reconnects,
            "tokenReconnects": self.token_reconnects,
            "lastMasterRefresh": self.last_master_refresh,
            "polls": self.polls,
            "pollErrors": self.poll_errors,
            "lastPollAt": _iso(self.last_poll_at),
            "lastPollError": self.last_poll_error,
            "lastReconcileAt": _iso(self.last_reconcile_at),
            "lastReconcile": self.last_reconcile,
            "lastError": self.last_error,
            "note": "Process-scoped: these counters reset when the server restarts.",
        }


_stream: Optional[MirrorStream] = None


def get_mirror_stream() -> MirrorStream:
    global _stream
    if _stream is None:
        _stream = MirrorStream()
    return _stream


async def shutdown_mirror_stream() -> None:
    global _stream
    if _stream is not None:
        await _stream.stop()
