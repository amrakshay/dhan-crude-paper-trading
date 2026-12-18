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

**It does not sell on a holiday.** A weekday with no NIFTY session would be
filled against yesterday's book. The 09:20 mark has already asked; if it found
no session the exit records SKIPPED and leaves everything for the next day,
which then reads as a day late -- erring towards reporting what is fine.

**The close-out ends the day's triggers.** R3's trigger is live "that day"
only; at 15:30 every ARMED leg becomes NOT_TRIGGERED so the next morning's
watcher never buys yesterday's mark (R6), and its contract is released from
the feed.
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import List, Optional

from src.btst_options.database.db_models.btst_options_models import (
    EXIT_KIND_TIME,
    RUN_CLOSE,
    RUN_EXIT,
    RUN_MARK,
    STATUS_COMPLETED,
    STATUS_SKIPPED,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.execution import LegExecutor
from src.core.time_utils import utc_now
from src.logging_config import get_logger
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.exit")

LATE_AFTER = timedelta(minutes=1)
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
    final: bool = False   # nothing left for a retry to do today
    notes: List[str] = field(default_factory=list)


class ExitService:
    def __init__(self, session, definition: StrategyDefinition,
                 parameters: BtstOptionsParameters, book=None):
        self.session = session
        self.definition = definition
        self.p = parameters
        self.legs = BtstOptionsLegRepository(session)
        self.sessions = BtstOptionsSessionRepository(session)
        self.executor = LegExecutor(session, definition, parameters, book=book)

    async def _no_session_today(self, today) -> bool:
        marks = await self.sessions.decided_session_dates(self.definition.key, RUN_MARK, [today])
        if marks:
            return False
        latest = await self.sessions.latest(self.definition.key, RUN_MARK)
        return bool(latest and latest.session_date == today and latest.status == STATUS_SKIPPED)

    async def run_exit(self, portfolio_id: int, now: datetime) -> ExitOutcome:
        today = now.date()
        started = utc_now()
        outcome = ExitOutcome(portfolio_id=portfolio_id, armed=self.executor.is_armed())
        due = await self.legs.due_for_exit(self.definition.key, today, portfolio_id)
        outcome.due = len(due)

        if due and await self._no_session_today(today):
            outcome.skipped = (f"{today} has no session (the 09:20 mark found none): "
                               f"{len(due)} leg(s) stay held for the next one.")
        elif due and not outcome.armed:
            outcome.skipped = (f"NOT ARMED: {len(due)} leg(s) would be sold now. "
                               f"Journalled only; they stay held.")
        elif due and not self.executor.may_execute(now):
            outcome.skipped = f"{now:%H:%M} is outside continuous trading; will retry."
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
        outcome.final = not still or (outcome.skipped is not None and (
            not outcome.armed or 'no session' in outcome.skipped))
        await self.sessions.create(
            strategy_key=self.definition.key, portfolio_id=portfolio_id, session_date=today,
            run_kind=RUN_EXIT, status=STATUS_SKIPPED if outcome.skipped else STATUS_COMPLETED,
            started_at=started, completed_at=utc_now(), message=self._message(outcome)[:1000],
        )
        await self.session.commit()
        if still:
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
