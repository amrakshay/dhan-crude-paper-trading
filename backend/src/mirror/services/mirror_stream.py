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
from datetime import timezone
from typing import Any, Dict, Optional

from src import config_utils
from src.core.time_utils import to_ist, utc_now
from src.logging_config import get_logger
from src.market.services import dhan_order_update_client as client
from src.mirror.database.db_models.mirror_models import SOURCE_STREAM, SOURCE_TRADE_BOOK
from src.mirror.services import order_update_parser as parser

logger = get_logger("mirror.stream")

TASK_NAME = "dhan-order-update"
STRATEGY_KEY = "nse-dhan-mirror"
IDLE_RECHECK_SECONDS = 5.0
BACKOFF_INITIAL = 1.0
BACKOFF_MAX = 30.0


def task_enabled() -> bool:
    return config_utils.get_property_value_boolean("mirror.stream_task_enabled", True)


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

        async def consume() -> None:
            stream = client.stream_messages(self._url) if self._url else client.stream_messages()
            async for payload in stream:
                self.last_message_at = utc_now()
                self.messages += 1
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
            await self.reconcile(cutoff=connected_at)
            while not consumer.done():
                if self._stopping or not self.wanted():
                    self._set("IDLE", "strategy switched off")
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

    async def reconcile(self, cutoff=None) -> Dict[str, Any]:
        """Today's trade book through the engine; returns what it found."""
        try:
            rows = (await client.fetch_todays_fills(self._trade_book_url)
                    if self._trade_book_url else await client.fetch_todays_fills())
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
        self.last_reconcile = (f"{len(rows)} trade(s) today, {len(states)} order(s) checked, "
                               f"{handled} new to the mirror.")
        return {"ok": True, "detail": self.last_reconcile}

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
