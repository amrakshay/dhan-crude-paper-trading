"""R5's 09:25 exit, and the 15:30 close-out of triggers that never traded.

**The exit is the `btst` defended exit, copied in shape** (backend CLAUDE.md
10h): bounded only at the BOTTOM -- a sale at 11:00 is worse than one at 09:25
and far better than none -- so the clock calls it on every tick from 09:25
until nothing due is left open. A sale after the grace minute is EXITED_LATE
with its delay; a contract already flat is NOT_HELD; a sale that did not
happen leaves the leg FAILED and still OPEN, and raises a CRITICAL condition
alert that collapses while it persists. A leg whose own option EXPIRES today
and is still held after the exit is in the same alert by name, because at the
close it settles at intrinsic value -- the backstop, not the plan.

**It sells only into TODAY'S trading, and proves that itself.** Either every
due contract has a last trade stamped today by the exchange, or NIFTY has bars
for today and the quote is fresh. On a holiday the exit records SKIPPED, keeps
the leg without raising the stuck alert, and the next session's sale is on
time, not late. With no proof either way it holds, alerts and asks again on
the next pass. Until 2026-12-28 this rested on the 09:20 mark having noticed
the holiday; on 2026-12-25 no mark ran and a leg was sold on Christmas Day.

**The close-out ends the day's triggers.** R3's trigger is live "that day"
only; at 15:30 every ARMED leg becomes NOT_TRIGGERED so the next morning's
watcher never buys yesterday's mark (R6), and its contract is released from
the feed.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Awaitable, Callable, Dict, List, Optional

from src.btst_options.database.db_models.btst_options_models import (
    EXIT_KIND_TIME,
    RUN_CLOSE,
    RUN_EXIT,
    STATUS_COMPLETED,
    STATUS_SKIPPED,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.execution import LegExecutor, next_trading_day
from src.btst_options.services.market_data import last_traded_on, session_traded
from src.core.time_utils import ist_now, utc_now
from src.logging_config import get_logger
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.exit")

LATE_AFTER = timedelta(minutes=1)
NO_SESSION = "NO_SESSION"
NO_PRICE = "NO_PRICE"
SessionCheck = Callable[[date], Awaitable[Optional[bool]]]
from src.connections.services.alert_catalogue import EVENT_BTST_OPTIONS_EXIT_STUCK as EVENT_EXIT_STUCK  # noqa: E402


@dataclass
class ExitOutcome:
    portfolio_id: int
    due: int = 0
    sold: int = 0
    late: int = 0
    not_held: int = 0
    still_open: int = 0
    skipped: Optional[str] = None
    armed: bool = True
    no_session: bool = False   # a holiday: held quietly, not stuck
    waiting: bool = False      # no price from today yet: retry on the next pass
    final: bool = False   # nothing left for a retry to do today
    notes: List[str] = field(default_factory=list)


class ExitService:
    def __init__(self, session, definition: StrategyDefinition,
                 parameters: BtstOptionsParameters, book=None,
                 check_session: Optional[SessionCheck] = None):
        self.session = session
        self.definition = definition
        self.p = parameters
        self.legs = BtstOptionsLegRepository(session)
        self.sessions = BtstOptionsSessionRepository(session)
        self.executor = LegExecutor(session, definition, parameters, book=book)
        self._check_session = check_session or (
            lambda day: session_traded(definition, parameters.underlying, day, ist_now()))
        self._answers: Dict[date, Optional[bool]] = {}

    async def _traded(self, day) -> Optional[bool]:
        """Did the market trade on `day`? None when it could not be asked."""
        if day not in self._answers:
            self._answers[day] = await self._check_session(day)
        return self._answers[day]

    async def _skip_holidays(self, due, today) -> None:
        """Move a due date off a day that turned out to be a holiday.

        `next_trading_day` knows weekends only. Without this a leg due on a
        holiday is sold on the next session and reported as DAYS late.
        """
        for leg in due:
            when = leg.exit_due_date
            while when < today and await self._traded(when) is False:
                when = next_trading_day(self.definition, when)
            if when != leg.exit_due_date:
                logger.info("BTST Options leg %s: exit due %s was a holiday; due %s",
                            leg.id, leg.exit_due_date, when)
                await self.legs.reschedule_exit(leg, when)
        await self.session.commit()

    async def _why_not_now(self, due, now: datetime) -> Optional[str]:
        """None when every due leg has a price from TODAY's trading.

        THE GUARD THAT WAS MISSING ON 2026-12-25. It used to rest on the 09:20
        mark having recorded a holiday; the app missed 09:20 that day, no mark
        ran, and the exit sold a leg on Christmas Day into a leftover quote.
        It now proves the session itself, and an unanswered question means
        "do not sell yet", never "carry on".
        """
        book = self.executor.book
        opened = datetime.combine(now.date(), self.definition.market_hours.open, tzinfo=now.tzinfo)
        # A leg already flat needs no price: `sell` only records NOT_HELD.
        rows = [book.get(str(leg.security_id)) for leg in due
                if await self.executor.held_quantity(leg) > 0]
        if all(last_traded_on(row, now.date()) for row in rows):
            return None
        traded = await self._traded(now.date())
        if traded is False:
            return NO_SESSION
        fresh = all(row and (row.get("ts") or 0) >= opened.timestamp() * 1000 for row in rows)
        if traded and fresh:
            return None  # the market is open; this contract has simply not traded yet
        return NO_PRICE

    async def run_exit(self, portfolio_id: int, now: datetime) -> ExitOutcome:
        today = now.date()
        started = utc_now()
        outcome = ExitOutcome(portfolio_id=portfolio_id, armed=self.executor.is_armed())
        due = await self.legs.due_for_exit(self.definition.key, today, portfolio_id)
        outcome.due = len(due)

        blocked = await self._why_not_now(due, now) if due else None
        if due and blocked != NO_SESSION:
            await self._skip_holidays(due, today)
        if blocked == NO_SESSION:
            outcome.no_session = True
            outcome.skipped = (f"{today} has no session (a market holiday): "
                               f"{len(due)} leg(s) stay held for the next one.")
        elif due and not outcome.armed:
            outcome.skipped = (f"NOT ARMED: {len(due)} leg(s) would be sold now. "
                               f"Journalled only; they stay held.")
        elif due and not self.executor.may_execute(now):
            outcome.skipped = f"{now:%H:%M} is outside continuous trading; will retry."
        elif blocked == NO_PRICE:
            outcome.waiting = True
            outcome.skipped = (f"No price from today's trading yet for {len(due)} due leg(s), so "
                               f"nothing was sold; retrying every pass.")
        else:
            scheduled = datetime.combine(today, self.p.exit_at, tzinfo=now.tzinfo)
            for leg in due:
                late = None
                if leg.exit_due_date < today:
                    late = int((now - datetime.combine(leg.exit_due_date, self.p.exit_at,
                                                       tzinfo=now.tzinfo)).total_seconds() // 60)
                elif now - scheduled > LATE_AFTER:
                    late = int((now - scheduled).total_seconds() // 60)
                result = await self.executor.sell(leg, kind=EXIT_KIND_TIME, now=now, late_minutes=late)
                if result.state in (S.EXITED, S.EXITED_LATE):
                    outcome.sold += 1
                    outcome.late += result.state == S.EXITED_LATE
                elif result.state == S.NOT_HELD:
                    outcome.not_held += 1
                else:
                    outcome.notes.append(f"{leg.option_type} {leg.strike}: {result.reason}")

        still = await self.legs.due_for_exit(self.definition.key, today, portfolio_id)
        outcome.still_open = len(still)
        # A holiday is NOT final: it is asked again through the day, so one wrong
        # "no session" at 09:25 costs a quarter of an hour, not the exit.
        outcome.final = not still or (outcome.skipped is not None and not outcome.armed
                                      and not outcome.no_session)
        status = STATUS_SKIPPED if outcome.skipped else STATUS_COMPLETED
        message = self._message(outcome)[:1000]
        last = await self.sessions.latest_for(self.definition.key, RUN_EXIT, today, portfolio_id)
        if last is None or (last.status, last.message) != (status, message):
            await self.sessions.create(
                strategy_key=self.definition.key, portfolio_id=portfolio_id, session_date=today,
                run_kind=RUN_EXIT, status=status,
                started_at=started, completed_at=utc_now(), message=message,
            )
        await self.session.commit()
        if still and not outcome.no_session:
            await self._raise_stuck(outcome, still, now)
        return outcome

    @staticmethod
    def _message(o: ExitOutcome) -> str:
        if o.skipped:
            return o.skipped
        if not o.due:
            return "Nothing was held overnight, so there was nothing to sell."
        text = (f"{o.due} due: {o.sold} sold ({o.late} late), {o.not_held} not held, "
                f"{o.still_open} still open.")
        return text + (" " + " ".join(o.notes) if o.notes else "")

    async def _raise_stuck(self, outcome: ExitOutcome, still, now) -> None:
        try:
            from src.connections.database.db_models.alert_model import SEVERITY_CRITICAL
            from src.connections.services.alert_service import AlertService

            expiring = [leg for leg in still if leg.expiry_date and leg.expiry_date <= now.date()]
            names = ", ".join(f"{leg.display_name or leg.security_id}" for leg in still)
            await AlertService(self.session).record_health(
                event=EVENT_EXIT_STUCK, strategy_key=self.definition.key,
                severity=SEVERITY_CRITICAL,
                title=f"{self.definition.label}: {len(still)} option leg(s) still held after the exit",
                body=(f"The {self.p.exit_at:%H:%M} exit ran at {now:%H:%M} IST and these are still "
                      f"held: {names}. {outcome.skipped or ''} The next pass retries and the sale "
                      f"will be recorded as LATE."
                      + (f" {len(expiring)} of them EXPIRE TODAY and settle at intrinsic value "
                         f"at the close if not sold." if expiring else "")),
            )
            await self.session.commit()
        except Exception:  # noqa: BLE001 - an alert must never lose the exit
            logger.exception("Could not raise the BTST Options stuck-exit alert")

    async def close_out(self, portfolio_id: int, now: datetime) -> int:
        """Every ARMED leg of today or earlier becomes NOT_TRIGGERED."""
        started = utc_now()
        armed = [leg for leg in await self.legs.watching(self.definition.key, portfolio_id)
                 if leg.state == S.ARMED and leg.session_date <= now.date()]
        for leg in armed:
            await self.legs.move(
                leg, S.NOT_TRIGGERED, at=utc_now(),
                reason=f"Rs {leg.trigger_price} never traded by {self.p.trigger_until:%H:%M:%S}.",
            )
        await self.sessions.create(
            strategy_key=self.definition.key, portfolio_id=portfolio_id, session_date=now.date(),
            run_kind=RUN_CLOSE, status=STATUS_COMPLETED, started_at=started, completed_at=utc_now(),
            message=f"{len(armed)} untriggered leg(s) closed out.",
        )
        await self.session.commit()
        return len(armed)
