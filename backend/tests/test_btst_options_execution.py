"""BTST Options (Sanket), Phase 4: the triggers, the stops, the exit, the close-out.

Orders go through the REAL paper engine against a real `MarketBook` row, so a
fill here is the pessimistic fill the live strategy will get: it pays the far
side of the book, never the trigger price.
"""
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from src.btst_options.database.db_models.btst_options_models import (
    EXIT_KIND_STOP,
    EXIT_KIND_TIME,
    RUN_CLOSE,
    RUN_EXIT,
    RUN_MARK,
    STATUS_COMPLETED,
    STATUS_SKIPPED,
    BtstOptionsSession,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.execution import next_trading_day
from src.btst_options.services.exit_service import ExitService
from src.btst_options.services.leg_watcher import BtstOptionsLegWatcher
from src.core.time_utils import IST, utc_now
from src.instruments.database.db_operations.instrument_repository import InstrumentRepository
from src.market.services.feed_manager import get_feed_manager
from src.portfolios.services.portfolio_service import PortfolioService
from src.positions.database.db_operations.position_repository import PositionRepository
from src.strategies.services.strategy_registry import get_strategy_registry

KEY = "nse-btst-options"
MON, TUE, WED = date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)
EXPIRY = date(2026, 12, 29)
CE = "71001"
LOT = 65


def _definition():
    return get_strategy_registry().require(KEY)


def _parameters():
    return BtstOptionsParameters.from_definition(_definition())


def at(day, hh, mm, ss=0):
    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=IST)


@pytest.fixture(autouse=True)
def armed():
    registry = get_strategy_registry()
    registry.set_armed(KEY, True)
    yield
    registry.set_armed(KEY, False)


@pytest.fixture
async def contract(db_session):
    await InstrumentRepository(db_session).upsert_many([{
        "security_id": CE, "exchange_id": "NSE", "exchange_segment": "NSE_FNO",
        "segment_code": 2, "instrument_type": "OPTIDX", "underlying_symbol": "NIFTY",
        "underlying_scrip": 26000, "trading_symbol": "NIFTY-Dec2026-26300-CE",
        "display_name": "NIFTY 29 DEC 26300 CALL", "expiry_date": EXPIRY,
        "strike_price": Decimal("26300"), "option_type": "CE", "lot_size": LOT,
        "tick_size": Decimal("0.05"), "is_active": True, "refreshed_at": utc_now(),
    }])
    await db_session.commit()


async def _portfolio(db_session, balance="300000"):
    portfolio = await PortfolioService(db_session).create(
        name="BTST Options exec", strategy_keys=[KEY], opening_balance=Decimal(balance))
    await db_session.commit()
    return portfolio.id


def quote(ltp, when, spread=Decimal("0.5"), depth_qty=100_000):
    """A real book row for the contract, stamped at `when`."""
    ltp = Decimal(str(ltp))
    bid, ask = float(ltp - spread / 2), float(ltp + spread / 2)
    book = get_feed_manager().book
    book.apply_packet({
        "security_id": int(CE), "segment": 2, "ltp": float(ltp), "volume": 1_000_000,
        "high": ask, "low": bid, "open": bid, "close": bid,
        "depth": [(depth_qty, depth_qty, 1, 1, bid, ask) for _ in range(5)],
    })
    book.get(CE)["ts"] = when.timestamp() * 1000
    return book


async def _armed_leg(db_session, pid, day=MON, mark="60", trigger="90", lots=6):
    record = BtstOptionsSession(
        strategy_key=KEY, portfolio_id=pid, session_date=day, run_kind=RUN_MARK,
        status=STATUS_COMPLETED, started_at=utc_now(), completed_at=utc_now(),
    )
    db_session.add(record)
    await db_session.flush()
    leg = await BtstOptionsLegRepository(db_session).create(
        state=S.ARMED, reason="marked", at=utc_now(), strategy_key=KEY, portfolio_id=pid,
        mark_session_id=record.id, session_date=day, option_type="CE", security_id=CE,
        display_name="NIFTY 29 DEC 26300 CALL", strike=Decimal("26300"), expiry_date=EXPIRY,
        lot_size=LOT, mark_price=Decimal(mark), trigger_price=Decimal(trigger), lots=lots,
        sizing_equity=Decimal("300000"),
    )
    await db_session.commit()
    return leg.id


async def _leg(db_session, leg_id):
    db_session.expire_all()
    return await BtstOptionsLegRepository(db_session).get(leg_id)


async def _held(db_session, pid):
    position = await PositionRepository(db_session).get_open_for_security(pid, CE)
    return int(position.net_quantity) if position else 0


def _watcher():
    return BtstOptionsLegWatcher(book=get_feed_manager().book)


# --- R3: the trigger -------------------------------------------------------------


async def test_below_the_trigger_nothing_happens(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid)
    quote("89.95", at(MON, 10, 0))
    assert await _watcher().run_once(at(MON, 10, 0)) == 0
    assert (await _leg(db_session, leg_id)).state == S.ARMED


async def test_at_the_trigger_it_buys_at_the_ask_and_sets_the_stop_from_the_fill(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid)
    quote("90", at(MON, 11, 0))
    assert await _watcher().run_once(at(MON, 11, 0)) == 1

    leg = await _leg(db_session, leg_id)
    assert leg.state == S.FILLED
    assert leg.quantity == 6 * LOT == await _held(db_session, pid)
    assert leg.entry_price >= Decimal("90.25")      # the ask, plus any slippage: never the trigger
    assert leg.stop_price == (leg.entry_price / 2 // Decimal("0.05")) * Decimal("0.05")
    assert leg.exit_due_date == TUE and leg.trigger_ltp == Decimal("90")
    assert "vs the trigger" in leg.state_reason


async def test_unarmed_a_trigger_is_journalled_and_nothing_is_bought(db_session, contract):
    get_strategy_registry().set_armed(KEY, False)
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid)
    quote("95", at(MON, 11, 0))
    await _watcher().run_once(at(MON, 11, 0))
    leg = await _leg(db_session, leg_id)
    assert leg.state == S.NOT_ENTERED and "NOT ARMED" in leg.state_reason
    assert await _held(db_session, pid) == 0


async def test_a_disabled_strategy_freezes_its_legs(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid)
    get_strategy_registry().set_enabled(KEY, False)
    quote("95", at(MON, 11, 0))
    assert await _watcher().run_once(at(MON, 11, 0)) == 0
    assert (await _leg(db_session, leg_id)).state == S.ARMED


async def test_yesterdays_mark_never_triggers_today(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid, day=MON)
    quote("95", at(TUE, 10, 0))
    assert await _watcher().run_once(at(TUE, 10, 0)) == 0
    assert (await _leg(db_session, leg_id)).state == S.ARMED


async def test_no_trigger_after_trigger_until_or_outside_the_session(db_session, contract):
    pid = await _portfolio(db_session)
    await _armed_leg(db_session, pid)
    quote("95", at(MON, 15, 30, 5))
    assert await _watcher().run_once(at(MON, 15, 30, 5)) == 0
    quote("95", at(MON, 9, 0))
    assert await _watcher().run_once(at(MON, 9, 0)) == 0


async def test_a_buy_the_portfolio_cannot_afford_is_not_entered(db_session, contract):
    pid = await _portfolio(db_session, balance="50000")
    leg_id = await _armed_leg(db_session, pid, lots=6)   # 390 x Rs 90 = Rs 35k... make it dear
    quote("400", at(MON, 11, 0))
    await _watcher().run_once(at(MON, 11, 0))
    leg = await _leg(db_session, leg_id)
    assert leg.state == S.NOT_ENTERED and "refused" in leg.state_reason
    assert await _held(db_session, pid) == 0


async def test_a_crash_after_filling_is_recovered_from_the_position_book(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid)
    repo = BtstOptionsLegRepository(db_session)
    leg = await repo.get(leg_id)
    await repo.move(leg, S.FILLING, at=utc_now(), reason="sent",
                    triggered_at=utc_now() - timedelta(minutes=5))
    await db_session.commit()
    quote("80", at(MON, 11, 0))
    await _watcher().run_once(at(MON, 11, 0))
    assert (await _leg(db_session, leg_id)).state == S.NOT_ENTERED   # nothing was held


# --- R4: the stop -------------------------------------------------------------------


async def _filled(db_session, pid, day=MON):
    leg_id = await _armed_leg(db_session, pid, day=day)
    quote("90", at(day, 11, 0))
    await _watcher().run_once(at(day, 11, 0))
    return leg_id


async def test_trigger_then_the_stop_sells_everything_held(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    leg = await _leg(db_session, leg_id)
    quote(leg.stop_price, at(MON, 13, 0))
    await _watcher().run_once(at(MON, 13, 0))
    leg = await _leg(db_session, leg_id)
    assert leg.state == S.STOPPED and leg.exit_kind == EXIT_KIND_STOP
    assert await _held(db_session, pid) == 0
    assert leg.gross_pnl < 0 and leg.charges > 0 and leg.net_pnl < leg.gross_pnl


async def test_a_gap_down_is_stopped_on_the_first_tick_of_the_morning_not_yesterdays(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    # Yesterday's last tick sits below the stop, but it is yesterday's.
    quote("30", at(MON, 15, 29))
    assert await _watcher().run_once(at(TUE, 9, 15, 0)) == 0
    quote("30", at(TUE, 9, 15, 1))
    await _watcher().run_once(at(TUE, 9, 15, 1))
    leg = await _leg(db_session, leg_id)
    assert leg.state == S.STOPPED and leg.exit_price < Decimal("30")


async def test_unarmed_a_stop_is_logged_and_the_position_stays_held(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    get_strategy_registry().set_armed(KEY, False)
    quote("10", at(MON, 13, 0))
    watcher = _watcher()
    await watcher.run_once(at(MON, 13, 0))
    await watcher.run_once(at(MON, 13, 0, 1))
    assert (await _leg(db_session, leg_id)).state == S.FILLED
    assert await _held(db_session, pid) == 6 * LOT


# --- R5: the 09:25 exit ---------------------------------------------------------------


async def _exit(db_session, pid, now):
    return await ExitService(db_session, _definition(), _parameters(),
                             book=get_feed_manager().book).run_exit(pid, now)


async def test_the_exit_sells_at_09_25_next_trading_day(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    quote("120", at(TUE, 9, 25))
    outcome = await _exit(db_session, pid, at(TUE, 9, 25, 10))
    leg = await _leg(db_session, leg_id)
    assert outcome.sold == 1 and outcome.final
    assert leg.state == S.EXITED and leg.exit_kind == EXIT_KIND_TIME and leg.gross_pnl > 0
    assert await _held(db_session, pid) == 0
    record = await BtstOptionsSessionRepository(db_session).latest(KEY, RUN_EXIT)
    assert record.status == STATUS_COMPLETED and "1 sold" in record.message


async def test_a_restart_at_09_40_sells_late_and_says_by_how_much(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    quote("120", at(TUE, 9, 40))
    await _exit(db_session, pid, at(TUE, 9, 40))
    leg = await _leg(db_session, leg_id)
    assert leg.state == S.EXITED_LATE and leg.exit_delay_minutes == 15


async def test_a_leg_already_stopped_is_not_due_and_a_flat_contract_is_not_held(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    # Somebody closed it by hand after it filled.
    from src.orders.services.order_service import OrderService
    from src.orders.database.db_operations.order_repository import OrderRepository
    quote("100", at(MON, 14, 0))
    await OrderService(OrderRepository(db_session), InstrumentRepository(db_session),
                       PositionRepository(db_session), book=get_feed_manager().book).submit_paper_order(
        security_id=CE, side="SELL", order_type="MARKET", lots=6, is_close_order=True,
        portfolio_id=pid, strategy_key=KEY, product="CARRYFORWARD")
    await db_session.commit()
    outcome = await _exit(db_session, pid, at(TUE, 9, 25))
    assert outcome.not_held == 1 and (await _leg(db_session, leg_id)).state == S.NOT_HELD


async def test_on_a_holiday_the_exit_waits_and_says_why(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    db_session.add(BtstOptionsSession(
        strategy_key=KEY, portfolio_id=pid, session_date=TUE, run_kind=RUN_MARK,
        status=STATUS_SKIPPED, started_at=utc_now(), completed_at=utc_now()))
    await db_session.commit()
    outcome = await _exit(db_session, pid, at(TUE, 9, 25))
    assert outcome.skipped and "no session" in outcome.skipped and outcome.final
    assert (await _leg(db_session, leg_id)).state == S.FILLED


async def test_an_exit_with_no_depth_stays_open_and_raises_the_stuck_alert(db_session, contract):
    from src.connections.database.db_models.alert_model import Alert
    from sqlalchemy import select

    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    quote("120", at(TUE, 9, 25), depth_qty=0)
    outcome = await _exit(db_session, pid, at(TUE, 9, 25))
    assert outcome.still_open == 1 and not outcome.final
    assert (await _leg(db_session, leg_id)).state == S.FAILED
    alerts = (await db_session.execute(select(Alert).where(Alert.strategy_key == KEY))).scalars().all()
    assert any("still held after the exit" in a.title for a in alerts)

    # The retry, once there is depth again, sells it LATE.
    quote("120", at(TUE, 9, 45))
    await _exit(db_session, pid, at(TUE, 9, 45))
    assert (await _leg(db_session, leg_id)).state == S.EXITED_LATE


async def test_unarmed_the_exit_journals_and_keeps_the_position(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _filled(db_session, pid)
    get_strategy_registry().set_armed(KEY, False)
    outcome = await _exit(db_session, pid, at(TUE, 9, 25))
    assert "NOT ARMED" in outcome.skipped
    assert (await _leg(db_session, leg_id)).state == S.FILLED


# --- the 15:30 close-out --------------------------------------------------------------


async def test_the_close_out_ends_the_days_untriggered_legs(db_session, contract):
    pid = await _portfolio(db_session)
    leg_id = await _armed_leg(db_session, pid)
    closed = await ExitService(db_session, _definition(), _parameters()).close_out(pid, at(MON, 15, 30))
    assert closed == 1
    leg = await _leg(db_session, leg_id)
    assert leg.state == S.NOT_TRIGGERED and "never traded" in leg.state_reason
    record = await BtstOptionsSessionRepository(db_session).latest(KEY, RUN_CLOSE)
    assert record.session_date == MON and "1 untriggered" in record.message


def test_a_friday_entry_is_due_on_monday():
    assert next_trading_day(_definition(), date(2026, 12, 18)) == MON


# --- the task is registered where the health page looks ------------------------------


def test_the_watcher_task_is_known_and_expected_only_while_enabled():
    from src.health.services import task_inspector

    assert "btst-options-legs" in task_inspector.TASK_DESCRIPTIONS
    registry = get_strategy_registry()
    assert "btst-options-legs" in task_inspector.expected_task_names(is_synthetic=True, feed_running=True)
    registry.set_enabled(KEY, False)
    assert "btst-options-legs" not in task_inspector.expected_task_names(is_synthetic=True, feed_running=True)
