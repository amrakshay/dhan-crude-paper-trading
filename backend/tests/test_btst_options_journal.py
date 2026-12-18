"""BTST Options (Sanket), Phase 2: the journal and the book of legs.

The tables are only as good as the rules their repositories enforce: three are
append-only, and a leg changes only through a checked, journalled `move`.
"""
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from src.btst_options.database.db_models.btst_options_models import (
    RUN_CLOSE,
    RUN_EXIT,
    RUN_MARK,
    STATUS_COMPLETED,
    STATUS_SKIPPED,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsCandidateRepository,
    BtstOptionsEventRepository,
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.core.time_utils import utc_now
from src.portfolios.services.portfolio_service import PortfolioService

KEY = "nse-btst-options"
DAY = date(2026, 12, 21)     # a Monday
NEXT = date(2026, 12, 22)


@pytest.fixture
async def portfolio_id(db_session):
    portfolio = await PortfolioService(db_session).create(
        name="BTST Options test", strategy_keys=[KEY], opening_balance=Decimal("300000"),
    )
    await db_session.commit()
    return portfolio.id


async def _mark(db_session, portfolio_id, day=DAY, status=STATUS_COMPLETED, kind=RUN_MARK):
    return await BtstOptionsSessionRepository(db_session).create(
        strategy_key=KEY, portfolio_id=portfolio_id, session_date=day,
        run_kind=kind, status=status, started_at=utc_now(), completed_at=utc_now(),
    )


async def _leg(db_session, portfolio_id, side="CE", state=S.ARMED, day=DAY, session=None):
    session = session or await _mark(db_session, portfolio_id, day)
    return await BtstOptionsLegRepository(db_session).create(
        state=state, reason="armed at 09:20", at=utc_now(),
        strategy_key=KEY, portfolio_id=portfolio_id, mark_session_id=session.id,
        session_date=day, option_type=side, security_id="12345",
        strike=Decimal("26300"), expiry_date=NEXT, lot_size=65,
        mark_price=Decimal("60"), trigger_price=Decimal("90"), lots=6,
        sizing_equity=Decimal("300000"),
    )


# --- append-only -----------------------------------------------------------------


@pytest.mark.parametrize(
    "repository",
    [BtstOptionsSessionRepository, BtstOptionsCandidateRepository, BtstOptionsEventRepository],
)
async def test_the_journal_tables_refuse_update_and_delete(db_session, repository):
    repo = repository(db_session)
    with pytest.raises(NotImplementedError, match="append-only"):
        await repo.update(1, status="X")
    with pytest.raises(NotImplementedError, match="append-only"):
        await repo.delete(1)


async def test_a_leg_refuses_the_generic_update_and_delete(db_session, portfolio_id):
    leg = await _leg(db_session, portfolio_id)
    repo = BtstOptionsLegRepository(db_session)
    with pytest.raises(NotImplementedError, match="move"):
        await repo.update(leg.id, state=S.FILLED)
    with pytest.raises(NotImplementedError, match="never deleted"):
        await repo.delete(leg.id)


# --- move ------------------------------------------------------------------------


async def test_a_full_round_trip_is_journalled_event_by_event(db_session, portfolio_id):
    repo = BtstOptionsLegRepository(db_session)
    leg = await _leg(db_session, portfolio_id)
    at = utc_now()
    await repo.move(leg, S.FILLING, reason="LTP 90.10 >= trigger 90", at=at,
                    ltp=Decimal("90.10"), triggered_at=at, trigger_ltp=Decimal("90.10"))
    await repo.move(leg, S.FILLED, reason="filled 390 @ 90.65", at=at,
                    entry_price=Decimal("90.65"), quantity=390, entered_at=at,
                    stop_price=Decimal("45.30"), exit_due_date=NEXT)
    await repo.move(leg, S.EXITED, reason="09:25 exit", at=at, exit_kind="TIME",
                    exit_price=Decimal("120"), exited_at=at, exit_delay_minutes=0)
    await db_session.commit()

    fresh = await repo.get(leg.id)
    assert fresh.state == S.EXITED and fresh.state_reason == "09:25 exit"
    assert fresh.entry_price == Decimal("90.65") and fresh.quantity == 390
    events = await BtstOptionsEventRepository(db_session).for_leg(leg.id)
    assert [(e.from_state, e.to_state) for e in events] == [
        (None, S.ARMED), (S.ARMED, S.FILLING), (S.FILLING, S.FILLED), (S.FILLED, S.EXITED),
    ]
    assert events[1].ltp == Decimal("90.10")


async def test_an_illegal_move_writes_nothing(db_session, portfolio_id):
    repo = BtstOptionsLegRepository(db_session)
    leg = await _leg(db_session, portfolio_id)
    with pytest.raises(S.IllegalTransition):
        await repo.move(leg, S.FILLED, reason="a fill nobody sent", at=utc_now())
    assert leg.state == S.ARMED
    assert len(await BtstOptionsEventRepository(db_session).for_leg(leg.id)) == 1


async def test_move_refuses_to_rewrite_a_legs_identity(db_session, portfolio_id):
    repo = BtstOptionsLegRepository(db_session)
    leg = await _leg(db_session, portfolio_id)
    for field in ("option_type", "session_date", "portfolio_id", "strategy_key", "state"):
        with pytest.raises(ValueError, match=field):
            await repo.move(leg, S.NOT_TRIGGERED, reason="x", at=utc_now(), **{field: None})
    assert leg.state == S.ARMED


async def test_a_leg_cannot_be_created_already_filled(db_session, portfolio_id):
    with pytest.raises(S.IllegalTransition):
        await _leg(db_session, portfolio_id, state=S.FILLED)


# --- R6 at the database ------------------------------------------------------------


async def test_one_leg_per_side_per_day_per_portfolio(db_session, portfolio_id):
    session = await _mark(db_session, portfolio_id)
    await _leg(db_session, portfolio_id, "CE", session=session)
    await _leg(db_session, portfolio_id, "PE", session=session)    # the other side is fine
    await db_session.commit()
    with pytest.raises(IntegrityError):
        await _leg(db_session, portfolio_id, "CE", session=session)
    await db_session.rollback()


# --- the lookups the jobs will use ---------------------------------------------------


async def test_watching_open_and_due_for_exit(db_session, portfolio_id):
    repo = BtstOptionsLegRepository(db_session)
    session = await _mark(db_session, portfolio_id)
    ce = await _leg(db_session, portfolio_id, "CE", session=session)
    pe = await _leg(db_session, portfolio_id, "PE", session=session)
    assert {leg.id for leg in await repo.watching(KEY, portfolio_id, DAY)} == {ce.id, pe.id}

    at = utc_now()
    await repo.move(ce, S.FILLING, reason="t", at=at)
    await repo.move(ce, S.FILLED, reason="f", at=at, exit_due_date=NEXT, quantity=390)
    await repo.move(pe, S.NOT_TRIGGERED, reason="15:30", at=at)

    assert [leg.id for leg in await repo.watching(KEY, portfolio_id)] == []
    assert [leg.id for leg in await repo.open_legs(KEY, portfolio_id)] == [ce.id]
    assert await repo.due_for_exit(KEY, DAY, portfolio_id) == []          # not yet
    assert [leg.id for leg in await repo.due_for_exit(KEY, NEXT, portfolio_id)] == [ce.id]
    # Still due the day after: a late exit is still owed.
    later = await repo.due_for_exit(KEY, NEXT + timedelta(days=1), portfolio_id)
    assert [leg.id for leg in later] == [ce.id]

    # A failed exit is still open, and still due.
    await repo.move(ce, S.FAILED, reason="refused", at=at)
    assert [leg.id for leg in await repo.due_for_exit(KEY, NEXT, portfolio_id)] == [ce.id]


async def test_ran_on_day_is_keyed_on_when_the_job_ran(db_session, portfolio_id):
    sessions = BtstOptionsSessionRepository(db_session)
    from src.core.time_utils import ist_now

    today = ist_now().date()
    assert not await sessions.ran_on_day(KEY, RUN_MARK, today)
    await _mark(db_session, portfolio_id, day=today)
    assert await sessions.ran_on_day(KEY, RUN_MARK, today)
    assert await sessions.ran_on_day(KEY, RUN_MARK, today, portfolio_id=portfolio_id)
    assert not await sessions.ran_on_day(KEY, RUN_MARK, today, portfolio_id=portfolio_id + 1)
    assert not await sessions.ran_on_day(KEY, RUN_EXIT, today)


async def test_missed_run_bounds_count_only_completed_runs(db_session, portfolio_id):
    sessions = BtstOptionsSessionRepository(db_session)
    await _mark(db_session, portfolio_id, day=date(2026, 12, 18), status=STATUS_SKIPPED)
    await _mark(db_session, portfolio_id, day=DAY)
    await _mark(db_session, portfolio_id, day=NEXT, kind=RUN_CLOSE)
    assert await sessions.first_completed_session(KEY) == DAY
    assert await sessions.decided_session_dates(
        KEY, RUN_MARK, [date(2026, 12, 18), DAY, NEXT]
    ) == [DAY]


async def test_candidates_are_stored_per_session_and_side(db_session, portfolio_id):
    session = await _mark(db_session, portfolio_id)
    repo = BtstOptionsCandidateRepository(db_session)
    await repo.add_many([
        {"session_id": session.id, "option_type": "CE", "security_id": "1",
         "strike": Decimal("26300"), "price": Decimal("64.10"), "in_range": True, "chosen": True},
        {"session_id": session.id, "option_type": "CE", "security_id": "2",
         "strike": Decimal("26200"), "price": Decimal("88"), "in_range": False, "chosen": False},
        {"session_id": session.id, "option_type": "PE", "security_id": "3",
         "strike": Decimal("25600"), "price": None, "in_range": False, "chosen": False},
    ])
    rows = await repo.for_session(session.id)
    assert [(r.option_type, r.strike) for r in rows] == [
        ("CE", Decimal("26200")), ("CE", Decimal("26300")), ("PE", Decimal("25600")),
    ]
