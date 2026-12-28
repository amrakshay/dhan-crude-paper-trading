"""The buy-stop (R3) and the stop-loss (R4), watched server-side.

A sibling of `swing/services/stop_monitor.py` and `chart_trading`'s bracket
monitor, with their shared rules kept identical: its own asyncio task, its own
database session, OFF the tick path, reading `MarketBook` rows only; never
acting on a `None` price; nothing while the strategy is disabled.

Rules that are this watcher's own:

* **Only while the market is open.** Between sessions the book holds the last
  traded prices, and a trigger or a stop evaluated against one would act on a
  price nobody can trade at.
* **A price older than the current session is not a price.** At 09:15:00 the
  book can still hold yesterday's last tick for a contract; a gap-down stop
  must act on the first REAL tick of the day, so a row whose `ts` predates
  today's open is skipped.
* **A trigger is live only on its own day and only until `trigger_until`.**
  An ARMED leg from yesterday that the 15:30 close-out missed is never bought
  today (R6); the close-out ends it.
* **Unarmed (or disarmed later): journalled, never placed.** A trigger moves
  the leg to NOT_ENTERED saying what it would have bought; a stop on a held leg
  is logged ONCE and left held, the same as `btst`'s unarmed exit.
"""
import asyncio
from datetime import datetime
from decimal import Decimal
import time as _time
from typing import Dict, Optional, Set, Tuple

from src import config_utils
from src.btst_options.services import leg_states as S
from src.btst_options.services import rules
from src.btst_options.database.db_models.btst_options_models import EXIT_KIND_STOP
from src.btst_options.services.market_data import last_traded_on
from src.core.time_utils import IST, ist_now, utc_now
from src.logging_config import get_logger
from src.strategies.services import market_clock

logger = get_logger("btst_options.leg_watcher")

TASK_NAME = "btst-options-legs"
STRATEGY_KEY = "nse-btst-options"
FILLING_GRACE_SECONDS = 60
# A sell that failed (refused, no depth, partial) is retried, but not twice a
# second: one market order every 30 s per leg is plenty and is not a flood.
SELL_RETRY_SECONDS = 30


class BtstOptionsLegWatcher:
    def __init__(self, book=None) -> None:
        self._book = book
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._in_flight: Set[int] = set()
        self._reported_unarmed: Set[Tuple[int, str]] = set()
        self._last_sell: Dict[int, float] = {}
        self.runs = 0
        self.triggers = 0
        self.stops = 0
        self.last_pass_at: Optional[str] = None
        self.watching: Optional[int] = None
        self.held: Optional[int] = None
        self.last_error: Optional[str] = None

    @staticmethod
    def _interval_seconds() -> float:
        return config_utils.get_property_value_int("btst_options.watch_interval_ms", 500) / 1000.0

    @staticmethod
    def enabled() -> bool:
        return config_utils.get_property_value_boolean("btst_options.watcher_enabled", True)

    @property
    def book(self):
        if self._book is None:
            from src.market.services.feed_manager import get_feed_manager

            self._book = get_feed_manager().book
        return self._book

    def status(self) -> dict:
        return {
            "running": self._task is not None and not self._task.done(),
            "runs": self.runs, "triggers": self.triggers, "stops": self.stops,
            "lastPassAt": self.last_pass_at, "watching": self.watching,
            "held": self.held, "lastError": self.last_error,
        }

    # --- lifecycle ---------------------------------------------------------------
    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if not self.enabled():
            logger.info("BTST Options leg watcher disabled (btst_options.watcher_enabled=false).")
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run(), name=TASK_NAME)
        logger.info("BTST Options leg watcher started (every %.0f ms)", self._interval_seconds() * 1000)

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    async def _run(self) -> None:
        interval = self._interval_seconds()
        while not self._stopping:
            await asyncio.sleep(interval)
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("BTST Options leg watcher pass failed")

    # --- prices --------------------------------------------------------------------
    def _ltp(self, security_id, now: datetime, definition) -> Optional[Decimal]:
        row = self.book.get(str(security_id))
        if not row or not row.get("ltp"):
            return None
        opened = datetime.combine(now.date(), definition.market_hours.open, tzinfo=IST)
        if (row.get("ts") or 0) < opened.timestamp() * 1000:
            return None  # yesterday's last tick, not today's price
        if not last_traded_on(row, now.date()):
            return None  # re-delivered today, but nothing traded today (a holiday)
        return Decimal(str(row["ltp"]))

    # --- one pass ------------------------------------------------------------------
    async def run_once(self, now: Optional[datetime] = None) -> int:
        """Returns the number of orders the pass attempted."""
        from src.btst_options.database.db_operations.btst_options_repository import (
            BtstOptionsLegRepository,
        )
        from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
        from src.btst_options.services.execution import LegExecutor
        from src.database.session import session_scope
        from src.strategies.services.strategy_registry import get_strategy_registry

        registry = get_strategy_registry()
        definition = registry.get(STRATEGY_KEY)
        if definition is None or not registry.is_enabled(STRATEGY_KEY):
            return 0
        now = now or ist_now()
        if not market_clock.is_market_open(definition, now):
            return 0
        parameters = BtstOptionsParameters.from_definition(definition)
        self.runs += 1
        acted = 0

        async with session_scope() as session:
            legs = BtstOptionsLegRepository(session)
            executor = LegExecutor(session, definition, parameters, book=self.book)
            watching = await legs.watching(STRATEGY_KEY)
            held = await legs.open_legs(STRATEGY_KEY)
            self.watching, self.held = len(watching), len(held)

            for leg in watching:
                if leg.state == S.FILLING:
                    if leg.id in self._in_flight:
                        continue
                    triggered = leg.triggered_at
                    if triggered is None or (utc_now() - triggered).total_seconds() > FILLING_GRACE_SECONDS:
                        await executor.reconcile_filling(leg)
                    continue
                if leg.session_date != now.date() or now.time() > parameters.trigger_until:
                    continue
                ltp = self._ltp(leg.security_id, now, definition)
                if not rules.trigger_hit(ltp, leg.trigger_price):
                    continue
                self.triggers += 1
                acted += 1
                self._in_flight.add(leg.id)
                try:
                    await executor.enter(leg, ltp, now)
                finally:
                    self._in_flight.discard(leg.id)

            for leg in held:
                if leg.stop_price is None or leg.id in self._in_flight:
                    continue
                ltp = self._ltp(leg.security_id, now, definition)
                if not rules.stop_hit(ltp, leg.stop_price):
                    continue
                if not executor.is_armed():
                    if (leg.id, "stop") not in self._reported_unarmed:
                        self._reported_unarmed.add((leg.id, "stop"))
                        logger.warning(
                            "BTST Options NOT ARMED: %s %s %s at LTP %s is through its stop %s; "
                            "it would be sold now. Journalled only; the position stays held.",
                            leg.session_date, leg.option_type, leg.strike, ltp, leg.stop_price,
                        )
                    continue
                if not executor.may_execute(now):
                    continue
                last = self._last_sell.get(leg.id)
                if last is not None and _time.monotonic() - last < SELL_RETRY_SECONDS:
                    continue
                self._last_sell[leg.id] = _time.monotonic()
                self.stops += 1
                acted += 1
                self._in_flight.add(leg.id)
                try:
                    await executor.sell(leg, kind=EXIT_KIND_STOP, now=now, ltp=ltp)
                finally:
                    self._in_flight.discard(leg.id)

        self.last_pass_at = now.isoformat()
        return acted


_watcher: Optional[BtstOptionsLegWatcher] = None


def get_btst_options_leg_watcher() -> BtstOptionsLegWatcher:
    global _watcher
    if _watcher is None:
        _watcher = BtstOptionsLegWatcher()
    return _watcher


async def shutdown_btst_options_leg_watcher() -> None:
    global _watcher
    if _watcher is not None:
        await _watcher.stop()
    _watcher = None
