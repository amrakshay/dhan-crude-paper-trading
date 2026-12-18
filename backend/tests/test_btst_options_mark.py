"""BTST Options (Sanket), Phase 3: the pre-flight, the 09:20 mark and the pins.

The chain and the session check are INJECTED: no test here reaches Dhan. The
instrument master is real rows in the test database, because the mark's
contract lookup is part of what is being tested.
"""
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal

import pytest

from src.btst_options.database.db_models.btst_options_models import (
    RUN_MARK,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_SKIPPED,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsCandidateRepository,
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.btst_options.services import module_hooks as hooks
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.market_data import ChainQuote, ChainRead
from src.btst_options.services.marker import MarkService, read_market
from src.core.time_utils import IST, utc_now
from src.instruments.database.db_operations.instrument_repository import InstrumentRepository
from src.portfolios.services.portfolio_service import PortfolioService
from src.strategies.services.strategy_registry import get_strategy_registry

KEY = "nse-btst-options"
MON = date(2026, 12, 21)
TUE = date(2026, 12, 22)          # a weekly expiry
NEXT_TUE = date(2026, 12, 29)
SPOT = Decimal("26000")
STRIKES = range(25500, 26600, 100)


def _definition():
    return get_strategy_registry().require(KEY)


def _parameters():
    return BtstOptionsParameters.from_definition(_definition())


def _sid(option_type, strike, expiry):
    return f"{option_type}{strike}-{expiry:%m%d}"


@pytest.fixture
async def master(db_session):
    rows = []
    for expiry in (TUE, NEXT_TUE):
        for strike in STRIKES:
            for option_type in ("CE", "PE"):
                rows.append({
                    "security_id": _sid(option_type, strike, expiry), "exchange_id": "NSE",
                    "exchange_segment": "NSE_FNO", "segment_code": 2,
                    "instrument_type": "OPTIDX", "underlying_symbol": "NIFTY",
                    "underlying_scrip": 26000,
                    "trading_symbol": f"NIFTY-{expiry:%b%d}-{strike}-{option_type}",
                    "display_name": f"NIFTY {expiry:%d %b} {strike} {option_type}",
                    "expiry_date": expiry, "strike_price": Decimal(strike),
                    "option_type": option_type, "lot_size": 65,
                    "tick_size": Decimal("0.05"), "is_active": True,
                    "refreshed_at": utc_now(),
                })
    await InstrumentRepository(db_session).upsert_many(rows)
    await db_session.commit()


async def _portfolio(db_session, balance="300000", name="BTST Options test"):
    portfolio = await PortfolioService(db_session).create(
        name=name, strategy_keys=[KEY], opening_balance=Decimal(balance),
    )
    await db_session.commit()
    return portfolio.id


def _price(option_type, strike):
    """A plausible chain: OTM calls above spot, OTM puts below, ~Rs 0.6/pt decay."""
    distance = strike - 26000 if option_type == "CE" else 26000 - strike
    return Decimal(max(5, 160 - distance // 3 * 1))


def _chain(expiry, prices=None, extra=()):
    prices = prices or {}
    quotes = [
        ChainQuote(
            security_id=_sid(t, k, expiry), option_type=t, strike=Decimal(k),
            last_price=prices.get((t, k), _price(t, k)),
        )
        for k in STRIKES for t in ("CE", "PE")
    ]
    return ChainRead(quotes=quotes + list(extra), spot=SPOT, at=utc_now())


class Calls:
    def __init__(self, chain=None, traded=True, fail=0):
        self.chain, self.traded, self.fail = chain, traded, fail
        self.expiries = []

    async def fetch(self, expiry):
        self.expiries.append(expiry)
        if self.fail:
            self.fail -= 1
            raise ConnectionError("dhan is down")
        return self.chain or _chain(expiry)

    async def session(self, day):
        return self.traded


async def _mark(db_session, portfolio_id, today=MON, calls=None):
    calls = calls or Calls()
    p = _parameters()
    read = await read_market(db_session, p, today, calls.fetch, calls.session)
    outcome = await MarkService(db_session, _definition(), p).mark_portfolio(portfolio_id, read)
    await db_session.commit()
    legs = {leg.option_type: leg for leg in
            await BtstOptionsLegRepository(db_session).for_day(KEY, today, portfolio_id)}
    return outcome, legs, calls


# --- the mark ---------------------------------------------------------------------


async def test_a_normal_day_arms_both_sides_at_six_lots(db_session, master):
    pid = await _portfolio(db_session)
    outcome, legs, calls = await _mark(db_session, pid)

    assert outcome.status == STATUS_COMPLETED and outcome.armed == 2 and outcome.lots == 6
    assert calls.expiries == [TUE]                          # Monday trades Tuesday's weekly
    ce, pe = legs["CE"], legs["PE"]
    assert ce.state == pe.state == S.ARMED
    # 160 - 300/3 = 60 at 26300 CE and 25700 PE: the nearest to 62.50.
    assert (ce.strike, ce.mark_price, ce.trigger_price) == (Decimal("26300"), Decimal("60"), Decimal("90.00"))
    assert (pe.strike, pe.mark_price) == (Decimal("25700"), Decimal("60"))
    assert ce.lots == 6 and ce.lot_size == 65 and ce.expiry_date == TUE
    assert ce.security_id == _sid("CE", 26300, TUE)
    assert ce.sizing_equity == Decimal("300000")
    assert ce.entry_price is None and ce.quantity is None      # nothing bought at the mark


async def test_the_session_and_every_candidate_are_journalled(db_session, master):
    pid = await _portfolio(db_session)
    await _mark(db_session, pid)
    record = await BtstOptionsSessionRepository(db_session).latest(KEY, RUN_MARK)
    assert record.status == STATUS_COMPLETED and record.expiry_date == TUE
    assert record.is_expiry_day is False and record.spot == SPOT and record.lots == 6
    assert '"triggerMultiple": "1.5"' in record.parameters_json

    rows = await BtstOptionsCandidateRepository(db_session).for_session(record.id)
    assert len(rows) == 2 * len(STRIKES)
    chosen = sorted((r.option_type, r.strike) for r in rows if r.chosen)
    assert chosen == [("CE", Decimal("26300")), ("PE", Decimal("25700"))]
    assert all(Decimal("50") <= r.price <= Decimal("75") for r in rows if r.in_range)


async def test_on_the_expiry_day_it_marks_next_weeks_chain(db_session, master):
    pid = await _portfolio(db_session)
    outcome, legs, calls = await _mark(db_session, pid, today=TUE)
    assert calls.expiries == [NEXT_TUE]
    assert legs["CE"].expiry_date == NEXT_TUE
    assert legs["CE"].security_id == _sid("CE", 26300, NEXT_TUE)
    record = await BtstOptionsSessionRepository(db_session).latest(KEY, RUN_MARK)
    assert record.is_expiry_day is True and "next week" in record.message


async def test_one_side_with_nothing_in_range_does_not_stop_the_other(db_session, master):
    pid = await _portfolio(db_session)
    # Every put far outside the range.
    prices = {("PE", k): Decimal("200") for k in STRIKES}
    outcome, legs, _ = await _mark(db_session, pid, calls=Calls(chain=_chain(TUE, prices)))
    assert legs["CE"].state == S.ARMED
    assert legs["PE"].state == S.NO_STRIKE and "No PE priced" in legs["PE"].state_reason
    assert outcome.armed == 1


async def test_a_quote_the_master_does_not_know_is_never_chosen(db_session, master):
    pid = await _portfolio(db_session)
    stranger = ChainQuote(security_id="UNKNOWN", option_type="CE",
                          strike=Decimal("26350"), last_price=Decimal("62.50"))
    _, legs, _ = await _mark(db_session, pid, calls=Calls(chain=_chain(TUE, extra=[stranger])))
    assert legs["CE"].security_id == _sid("CE", 26300, TUE)


async def test_lots_follow_this_portfolios_own_equity(db_session, master):
    pid = await _portfolio(db_session, balance="175000")
    _, legs, _ = await _mark(db_session, pid)
    assert legs["CE"].lots == legs["PE"].lots == 3


async def test_below_one_lots_capital_the_legs_record_why_and_never_arm(db_session, master):
    pid = await _portfolio(db_session, balance="40000")
    outcome, legs, _ = await _mark(db_session, pid)
    assert legs["CE"].state == legs["PE"].state == S.NO_CAPITAL
    assert "below one lot" in legs["CE"].state_reason
    # The strike it WOULD have traded is still recorded.
    assert legs["CE"].strike == Decimal("26300") and outcome.armed == 0


async def test_a_holiday_is_skipped_with_a_reason_and_no_chain_is_read(db_session, master):
    pid = await _portfolio(db_session)
    outcome, legs, calls = await _mark(db_session, pid, calls=Calls(traded=False))
    assert outcome.status == STATUS_SKIPPED
    assert legs["CE"].state == legs["PE"].state == S.NO_SESSION
    assert "holiday" in legs["CE"].state_reason
    assert calls.expiries == []


async def test_a_session_check_that_cannot_answer_does_not_cancel_the_day(db_session, master):
    pid = await _portfolio(db_session)
    _, legs, _ = await _mark(db_session, pid, calls=Calls(traded=None))
    assert legs["CE"].state == S.ARMED


async def test_a_transient_chain_failure_is_retried(db_session, master):
    pid = await _portfolio(db_session)
    _, legs, calls = await _mark(db_session, pid, calls=Calls(fail=2))
    assert len(calls.expiries) == 3 and legs["CE"].state == S.ARMED


async def test_a_chain_that_never_answers_fails_the_mark_on_its_legs(db_session, master):
    pid = await _portfolio(db_session)
    outcome, legs, _ = await _mark(db_session, pid, calls=Calls(fail=5))
    assert outcome.status == STATUS_FAILED
    assert legs["CE"].state == legs["PE"].state == S.MARK_FAILED
    assert "ConnectionError" in legs["CE"].state_reason


async def test_no_tradeable_expiry_in_the_master_fails_the_mark_and_says_refresh(db_session):
    pid = await _portfolio(db_session)
    outcome, legs, calls = await _mark(db_session, pid)
    assert outcome.status == STATUS_FAILED and calls.expiries == []
    assert "Refresh the instrument master" in legs["CE"].state_reason


# --- the job: once per portfolio per day, inside its window --------------------------


class FakeScheduler:
    """The parts of SwingScheduler the hooks use, with its real attempt clock."""

    def __init__(self, portfolios):
        from src.swing.services.scheduler import SwingScheduler

        self._real = SwingScheduler()
        self._portfolio_ids = portfolios
        self.last_error = None

    def __getattr__(self, name):
        return getattr(self._real, name)

    async def _portfolios(self, strategy_key):
        return list(self._portfolio_ids)


async def test_the_job_marks_each_portfolio_once_and_refuses_a_second_mark(db_session, master, monkeypatch):
    monkeypatch.setattr(hooks, "_sync_pins", _no_pins)
    first = await _portfolio(db_session, name="one")
    second = await _portfolio(db_session, balance="100000", name="two")
    calls = Calls()
    now = datetime(2026, 12, 21, 9, 20, 5, tzinfo=IST)

    run = await hooks._run_mark(FakeScheduler([first, second]), _definition(), _parameters(), now,
                                fetch_chain=calls.fetch, check_session=calls.session)
    assert run.ok and run.portfolios == 2
    assert calls.expiries == [TUE], "ONE chain read shared by every portfolio"
    legs = BtstOptionsLegRepository(db_session)
    assert {leg.lots for leg in await legs.for_day(KEY, MON, second)} == {2}

    # A restart a minute later: the journal, not memory, refuses the second mark.
    again = await hooks._run_mark(FakeScheduler([first, second]), _definition(), _parameters(), now,
                                  fetch_chain=calls.fetch, check_session=calls.session)
    assert "Already marked" in again.detail and calls.expiries == [TUE]


async def _no_pins(definition):
    return None


@pytest.mark.parametrize(
    "hhmm, mark_runs",
    [((9, 19), False), ((9, 20), True), ((9, 25), True), ((9, 26), False), ((11, 0), False)],
)
async def test_the_mark_runs_only_between_09_20_and_09_25(monkeypatch, hhmm, mark_runs):
    ran = []

    async def fake_mark(scheduler, definition, parameters, now, **kwargs):
        ran.append(now)
        from src.strategies.services.scheduling import JobRun
        return JobRun(strategy_key=KEY, kind=RUN_MARK, at=now)

    async def fake_preflight(*args, **kwargs):
        from src.strategies.services.scheduling import JobRun
        return JobRun(strategy_key=KEY, kind=hooks.JOB_PREFLIGHT, at=args[-1])

    monkeypatch.setattr(hooks, "_run_mark", fake_mark)
    monkeypatch.setattr(hooks, "_run_preflight", fake_preflight)
    monkeypatch.setattr(hooks, "_sync_pins", _no_pins)
    now = datetime(2026, 12, 21, *hhmm, tzinfo=IST)
    await hooks.tick_strategy(FakeScheduler([]), _definition(), now)
    assert bool(ran) is mark_runs


async def test_nothing_runs_on_a_weekend(monkeypatch):
    called = []
    monkeypatch.setattr(hooks, "_sync_pins", lambda d: called.append(d))
    saturday = datetime(2026, 12, 19, 9, 20, tzinfo=IST)
    assert await hooks.tick_strategy(FakeScheduler([]), _definition(), saturday) == []
    assert called == []


async def test_the_bar_refresh_fetches_niftys_index_bar_and_never_an_option(monkeypatch):
    from src.daily_bars.services import daily_bar_service

    seen = []

    async def fake_refresh(self, strategy, **kwargs):
        seen.append(strategy)

        class Result:
            refreshed, failed, unresolved = [object()], [], []
        return Result()

    monkeypatch.setattr(daily_bar_service.DailyBarRefreshService, "refresh_strategy", fake_refresh)
    scheduler = FakeScheduler([])
    run = await hooks._run_bars(scheduler, _definition(), datetime(2026, 12, 21, 15, 45, tzinfo=IST))
    assert run.ok and "1 refreshed" in run.detail
    assert seen[0].instrument_sets == ()
    assert seen[0].reference_instrument("regime_index").exchange_segment == "IDX_I"


async def test_with_no_credentials_the_bar_refresh_warns_and_retries_later(db_session, monkeypatch):
    from src import config_utils

    monkeypatch.setattr(config_utils, "get_property_value",
                        lambda key, default=None: "" if key.startswith("dhan.") else default)
    run = await hooks._run_bars(FakeScheduler([]), _definition(),
                                datetime(2026, 12, 21, 15, 45, tzinfo=IST))
    assert not run.ok and "not refreshed" in run.detail


# --- pins --------------------------------------------------------------------------


class FakeFeed:
    def __init__(self):
        self.pins, self.resyncs, self.is_synthetic = {}, 0, False

    def pinned_instruments(self, key):
        return set(self.pins.get(key, set()))

    def pin_instruments(self, key, ids):
        self.pins[key] = set(ids)

    async def resync(self):
        self.resyncs += 1


async def test_pins_follow_the_live_legs_and_resync_only_on_a_change(db_session, master):
    from src.btst_options.services.pins import sync_pins

    pid = await _portfolio(db_session)
    _, legs, _ = await _mark(db_session, pid)
    feed = FakeFeed()

    assert await sync_pins(_definition(), feed) == {legs["CE"].security_id, legs["PE"].security_id}
    assert await sync_pins(_definition(), feed) is None and feed.resyncs == 1

    # The put's trigger expires; the call is bought and held overnight.
    repo, at = BtstOptionsLegRepository(db_session), utc_now()
    await repo.move(legs["PE"], S.NOT_TRIGGERED, reason="15:30", at=at)
    await repo.move(legs["CE"], S.FILLING, reason="t", at=at)
    await repo.move(legs["CE"], S.FILLED, reason="f", at=at, exit_due_date=TUE)
    await db_session.commit()
    assert await sync_pins(_definition(), feed) == {legs["CE"].security_id}

    await repo.move(legs["CE"], S.EXITED, reason="09:25", at=at)
    await db_session.commit()
    assert await sync_pins(_definition(), feed) == set()
    assert feed.resyncs == 3


# --- missed runs ---------------------------------------------------------------------


async def test_a_trading_day_with_no_completed_mark_is_reported_missed(db_session, master):
    pid = await _portfolio(db_session)
    await _mark(db_session, pid, today=MON)
    missed = await hooks.detect_missed(
        _definition(), db_session, [date(2026, 12, 18), MON, TUE]
    )
    # Before the first mark is not missed; Tuesday has no mark.
    assert [(m.kind, m.sessions) for m in missed] == [(RUN_MARK, [TUE])]


# --- pre-flight ---------------------------------------------------------------------


async def test_preflight_refreshes_an_empty_master_and_reports_what_it_cannot_fix(db_session, monkeypatch):
    from src.btst_options.services import preflight

    refreshed = []

    async def refresh():
        refreshed.append(True)

    feed = FakeFeed()
    feed.is_synthetic = True
    result = await preflight.run_preflight(
        _definition(), _parameters(), MON, datetime(2026, 12, 21, 8, 45, tzinfo=IST),
        refresh_master=refresh, feed_manager=feed,
    )
    assert refreshed == [True] and result.master_refreshed
    assert not result.ok
    assert any("instrument master" in one for one in result.problems)
    assert any("SYNTHETIC" in one for one in result.problems)
    assert preflight.LAST[KEY] is result


async def test_preflight_with_a_current_master_does_not_refresh_it(db_session, master, monkeypatch):
    from src.btst_options.services import preflight

    async def refresh():  # pragma: no cover - must not be called
        raise AssertionError("refreshed a current master")

    result = await preflight.run_preflight(
        _definition(), _parameters(), TUE, datetime(2026, 12, 22, 8, 45, tzinfo=IST),
        refresh_master=refresh, feed_manager=FakeFeed(),
    )
    assert result.expiry == NEXT_TUE and not result.master_refreshed
