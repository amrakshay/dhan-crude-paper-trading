"""BTST Options data access.

Three of the four repositories are APPEND-ONLY, enforced rather than
documented, the way the equity BTST and swing journals are: `BaseRepository`
hands every subclass an `update` and a `delete`, and a decision record that can
be edited is not a record of what was decided.

`BtstOptionsLegRepository` is the exception, and it is narrower than
`BaseRepository` lets it be: the generic `update` and `delete` are refused, and
the ONLY way to change a leg is `move`, which checks the transition against
`leg_states`, writes the event, and then changes the row.
"""
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sqlalchemy import and_, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.btst_options.database.db_models.btst_options_models import (
    RUN_MARK,
    STATUS_COMPLETED,
    BtstOptionsCandidate,
    BtstOptionsEvent,
    BtstOptionsLeg,
    BtstOptionsSession,
)
from src.btst_options.services import leg_states
from src.core.base_repository import BaseRepository
from src.core.time_utils import ist_day_bounds_utc
from src.logging_config import get_logger

logger = get_logger("btst_options.journal")


class _AppendOnly:
    async def update(self, *args, **kwargs):  # noqa: D102 - refuses by design
        raise NotImplementedError(
            f"{type(self).__name__} is append-only. A record is never edited; "
            f"if the system reconsiders, it writes a new one."
        )

    async def delete(self, *args, **kwargs):  # noqa: D102 - refuses by design
        raise NotImplementedError(
            f"{type(self).__name__} is append-only. A record is never deleted; "
            f"the journal is the audit trail."
        )


# --- sessions ---------------------------------------------------------------------


class BtstOptionsSessionRepository(_AppendOnly, BaseRepository[BtstOptionsSession]):
    def __init__(self, session: AsyncSession):
        super().__init__(session, BtstOptionsSession)

    async def create(self, **fields: Any) -> BtstOptionsSession:
        record = BtstOptionsSession(**fields)
        self.session.add(record)
        await self.session.flush()
        return record

    async def ran_on_day(
        self, strategy_key: str, run_kind: str, day: date,
        portfolio_id: Optional[int] = None,
    ) -> bool:
        """Did this job already RUN on that IST day? Keyed on `started_at`.

        The durable half of the once-a-day guard: a second MARK would arm a
        second pair of legs (the unique constraint would refuse it, loudly), and
        a restart clears the in-memory half.
        """
        start, end = ist_day_bounds_utc(day)
        clauses = [
            BtstOptionsSession.strategy_key == strategy_key,
            BtstOptionsSession.run_kind == run_kind,
            BtstOptionsSession.started_at >= start,
            BtstOptionsSession.started_at < end,
        ]
        if portfolio_id is not None:
            clauses.append(BtstOptionsSession.portfolio_id == int(portfolio_id))
        result = await self.session.execute(
            select(func.count(BtstOptionsSession.id)).where(and_(*clauses))
        )
        return int(result.scalar_one() or 0) > 0

    async def sessions_completed_on(
        self, strategy_key: str, session_date: date, run_kind: str
    ) -> List[BtstOptionsSession]:
        result = await self.session.execute(
            select(BtstOptionsSession).where(
                and_(
                    BtstOptionsSession.strategy_key == strategy_key,
                    BtstOptionsSession.session_date == session_date,
                    BtstOptionsSession.run_kind == run_kind,
                    BtstOptionsSession.status == STATUS_COMPLETED,
                )
            )
        )
        return list(result.scalars().all())

    async def decided_session_dates(
        self, strategy_key: str, run_kind: str, dates: Sequence[date]
    ) -> List[date]:
        """Which of `dates` have a COMPLETED run of this kind. For missed runs."""
        if not dates:
            return []
        result = await self.session.execute(
            select(BtstOptionsSession.session_date)
            .where(
                and_(
                    BtstOptionsSession.strategy_key == strategy_key,
                    BtstOptionsSession.run_kind == run_kind,
                    BtstOptionsSession.status == STATUS_COMPLETED,
                    BtstOptionsSession.session_date.in_(list(dates)),
                )
            )
            .distinct()
        )
        return sorted({value for value in result.scalars().all() if value})

    async def first_completed_session(self, strategy_key: str) -> Optional[date]:
        """The first COMPLETED MARK: the lower bound for missed-mark detection.

        Of the MARK only. Switching the strategy on after the close runs a
        CLOSE at once, and counting that made 2026-12-18 -- enabled at 23:29 --
        a "missed mark" that alerted 226 times.
        """
        result = await self.session.execute(
            select(func.min(BtstOptionsSession.session_date)).where(
                and_(
                    BtstOptionsSession.strategy_key == strategy_key,
                    BtstOptionsSession.run_kind == RUN_MARK,
                    BtstOptionsSession.status == STATUS_COMPLETED,
                )
            )
        )
        return result.scalar_one_or_none()

    async def latest_for(self, strategy_key: str, run_kind: str, session_date: date,
                         portfolio_id: int) -> Optional[BtstOptionsSession]:
        result = await self.session.execute(
            select(BtstOptionsSession).where(and_(
                BtstOptionsSession.strategy_key == strategy_key,
                BtstOptionsSession.run_kind == run_kind,
                BtstOptionsSession.session_date == session_date,
                BtstOptionsSession.portfolio_id == int(portfolio_id),
            )).order_by(desc(BtstOptionsSession.id)).limit(1)
        )
        return result.scalar_one_or_none()

    async def latest(
        self, strategy_key: str, run_kind: Optional[str] = None
    ) -> Optional[BtstOptionsSession]:
        query = select(BtstOptionsSession).where(BtstOptionsSession.strategy_key == strategy_key)
        if run_kind:
            query = query.where(BtstOptionsSession.run_kind == run_kind)
        result = await self.session.execute(
            query.order_by(desc(BtstOptionsSession.started_at), desc(BtstOptionsSession.id)).limit(1)
        )
        return result.scalar_one_or_none()

    async def list_recent(self, strategy_key: str, limit: int = 30) -> List[BtstOptionsSession]:
        result = await self.session.execute(
            select(BtstOptionsSession)
            .where(BtstOptionsSession.strategy_key == strategy_key)
            .order_by(desc(BtstOptionsSession.started_at), desc(BtstOptionsSession.id))
            .limit(int(limit))
        )
        return list(result.scalars().all())


# --- candidates ---------------------------------------------------------------------


class BtstOptionsCandidateRepository(_AppendOnly, BaseRepository[BtstOptionsCandidate]):
    def __init__(self, session: AsyncSession):
        super().__init__(session, BtstOptionsCandidate)

    async def add_many(self, rows: Iterable[Dict[str, Any]]) -> int:
        records = [BtstOptionsCandidate(**row) for row in rows]
        self.session.add_all(records)
        await self.session.flush()
        return len(records)

    async def for_session(self, session_id: int) -> List[BtstOptionsCandidate]:
        result = await self.session.execute(
            select(BtstOptionsCandidate)
            .where(BtstOptionsCandidate.session_id == int(session_id))
            .order_by(BtstOptionsCandidate.option_type, BtstOptionsCandidate.strike)
        )
        return list(result.scalars().all())


# --- events -------------------------------------------------------------------------


class BtstOptionsEventRepository(_AppendOnly, BaseRepository[BtstOptionsEvent]):
    def __init__(self, session: AsyncSession):
        super().__init__(session, BtstOptionsEvent)

    async def for_leg(self, leg_id: int) -> List[BtstOptionsEvent]:
        result = await self.session.execute(
            select(BtstOptionsEvent)
            .where(BtstOptionsEvent.leg_id == int(leg_id))
            .order_by(BtstOptionsEvent.at, BtstOptionsEvent.id)
        )
        return list(result.scalars().all())


# --- legs ---------------------------------------------------------------------------

# The columns `move` may change. Identity -- which strategy, portfolio, day and
# side, and which mark created it -- never changes once written.
_IMMUTABLE = frozenset(
    {"id", "strategy_key", "portfolio_id", "mark_session_id", "session_date",
     "option_type", "state", "state_reason", "created_at", "updated_at"}
)
MOVABLE_FIELDS = frozenset(
    column.name for column in BtstOptionsLeg.__table__.columns
) - _IMMUTABLE


class BtstOptionsLegRepository(BaseRepository[BtstOptionsLeg]):
    """The book of legs. Changed ONLY through `move`."""

    def __init__(self, session: AsyncSession):
        super().__init__(session, BtstOptionsLeg)
        self.events = BtstOptionsEventRepository(session)

    async def update(self, *args, **kwargs):  # noqa: D102 - refuses by design
        raise NotImplementedError(
            "A leg changes only through BtstOptionsLegRepository.move, which "
            "checks the transition and journals it."
        )

    async def delete(self, *args, **kwargs):  # noqa: D102 - refuses by design
        raise NotImplementedError(
            "A leg is never deleted: it carries the realised result of a trade."
        )

    async def create(
        self, *, state: str, reason: str, at: datetime, **fields: Any
    ) -> BtstOptionsLeg:
        """A new leg, in ARMED or a mark outcome, with its creation event."""
        leg_states.check_initial(state)
        leg = BtstOptionsLeg(state=state, state_reason=reason[:500], **fields)
        self.session.add(leg)
        await self.session.flush()
        self.session.add(BtstOptionsEvent(
            leg_id=leg.id, from_state=None, to_state=state, at=at, reason=reason[:500],
        ))
        await self.session.flush()
        return leg

    async def move(
        self,
        leg: BtstOptionsLeg,
        new_state: str,
        *,
        reason: str,
        at: datetime,
        ltp=None,
        order_id: Optional[int] = None,
        **fields: Any,
    ) -> BtstOptionsLeg:
        """Change a leg's state: checked, journalled, then applied.

        Refuses a transition the table does not allow and any field that is
        not a movable column, BEFORE writing anything.
        """
        leg_states.check_transition(leg.state, new_state)
        unknown = set(fields) - MOVABLE_FIELDS
        if unknown:
            raise ValueError(f"cannot set {', '.join(sorted(unknown))} on a leg")

        self.session.add(BtstOptionsEvent(
            leg_id=leg.id, from_state=leg.state, to_state=new_state, at=at,
            ltp=ltp, order_id=order_id, reason=reason[:500],
        ))
        for name, value in fields.items():
            setattr(leg, name, value)
        leg.state = new_state
        leg.state_reason = reason[:500]
        await self.session.flush()
        logger.info(
            "BTST Options leg %s %s %s: %s",
            leg.session_date, leg.option_type, new_state, reason,
        )
        return leg

    async def get(self, leg_id: int) -> Optional[BtstOptionsLeg]:
        return await self.get_by_id(int(leg_id))

    async def _in_states(
        self, strategy_key: str, states: Iterable[str], portfolio_id: Optional[int] = None,
        session_date: Optional[date] = None,
    ) -> List[BtstOptionsLeg]:
        clauses = [
            BtstOptionsLeg.strategy_key == strategy_key,
            BtstOptionsLeg.state.in_(sorted(states)),
        ]
        if portfolio_id is not None:
            clauses.append(BtstOptionsLeg.portfolio_id == int(portfolio_id))
        if session_date is not None:
            clauses.append(BtstOptionsLeg.session_date == session_date)
        result = await self.session.execute(
            select(BtstOptionsLeg).where(and_(*clauses))
            .order_by(BtstOptionsLeg.session_date, BtstOptionsLeg.option_type)
        )
        return list(result.scalars().all())

    async def watching(self, strategy_key: str, portfolio_id: Optional[int] = None,
                       session_date: Optional[date] = None) -> List[BtstOptionsLeg]:
        """Legs whose trigger is live (ARMED) or whose BUY is in flight (FILLING)."""
        return await self._in_states(strategy_key, leg_states.WATCHING, portfolio_id, session_date)

    async def open_legs(self, strategy_key: str,
                        portfolio_id: Optional[int] = None) -> List[BtstOptionsLeg]:
        """Legs still held: FILLED, or FAILED (an exit that did not sell)."""
        return await self._in_states(strategy_key, leg_states.OPEN, portfolio_id)

    async def reschedule_exit(self, leg: BtstOptionsLeg, day: date) -> None:
        """The due date fell on a holiday. The state does not change, so no `move`."""
        leg.exit_due_date = day
        await self.session.flush()

    async def due_for_exit(self, strategy_key: str, today: date,
                           portfolio_id: Optional[int] = None) -> List[BtstOptionsLeg]:
        """Open legs whose time exit is due today or earlier (a late one included)."""
        return [
            leg for leg in await self.open_legs(strategy_key, portfolio_id)
            if leg.exit_due_date is not None and leg.exit_due_date <= today
        ]

    async def for_day(self, strategy_key: str, session_date: date,
                      portfolio_id: Optional[int] = None) -> List[BtstOptionsLeg]:
        return await self._in_states(strategy_key, leg_states.STATES, portfolio_id, session_date)

    async def list_recent(self, strategy_key: str, limit: int = 60) -> List[BtstOptionsLeg]:
        result = await self.session.execute(
            select(BtstOptionsLeg)
            .where(BtstOptionsLeg.strategy_key == strategy_key)
            .order_by(desc(BtstOptionsLeg.session_date), BtstOptionsLeg.option_type)
            .limit(int(limit))
        )
        return list(result.scalars().all())
