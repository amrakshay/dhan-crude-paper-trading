"""BTST Options (Sanket), Phase 2: the rules as pure functions, and the leg
state machine. BTST_OPTIONS_PLAN.md sections 2 and 3.2.

The worked examples come from the experiment (experiments/sanket-btst-momentum):
a 60 mark arms a 90 trigger; a 90 fill stops at 45.
"""
from datetime import date
from decimal import Decimal

import pytest

from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.rules import (
    Candidate,
    RuleError,
    choose_expiry,
    choose_strike,
    is_expiry_day,
    lots_for,
    round_down_to_tick,
    round_up_to_tick,
    stop_hit,
    stop_price,
    trigger_hit,
    trigger_price,
)
from src.strategies.services.strategy_registry import get_strategy_registry

D = Decimal


@pytest.fixture(scope="module")
def p():
    return BtstOptionsParameters.from_definition(
        get_strategy_registry().require("nse-btst-options")
    )


# --- ticks, trigger and stop ---------------------------------------------------------


def test_his_worked_example_60_arms_90_and_a_90_fill_stops_at_45(p):
    assert trigger_price(D("60"), p) == D("90.00")
    assert stop_price(D("90"), p) == D("45.00")


def test_the_trigger_rounds_UP_and_the_stop_rounds_DOWN_to_the_tick(p):
    # 1.5 x 62.35 = 93.525 -> 93.55, never 93.50: a buy-stop never fires early.
    assert trigger_price(D("62.35"), p) == D("93.55")
    # 0.5 x 93.55 = 46.775 -> 46.75, never 46.80: a stop never fires early.
    assert stop_price(D("93.55"), p) == D("46.75")
    assert round_up_to_tick(D("10.00")) == D("10.00")
    assert round_down_to_tick(D("10.00")) == D("10.00")
    assert round_up_to_tick(D("10.01")) == D("10.05")
    assert round_down_to_tick(D("10.04")) == D("10.00")


def test_the_stop_is_half_the_ACTUAL_fill_not_half_the_trigger(p):
    """A market BUY walks the book; the stop is a percentage of what was paid."""
    trigger = trigger_price(D("60"), p)
    assert stop_price(D("94.30"), p) == D("47.15") != stop_price(trigger, p)


def test_a_trigger_or_stop_fires_at_the_level_and_never_without_a_price():
    assert trigger_hit(D("90"), D("90")) and trigger_hit(D("90.05"), D("90"))
    assert not trigger_hit(D("89.95"), D("90"))
    assert stop_hit(D("45"), D("45")) and stop_hit(D("44.95"), D("45"))
    assert not stop_hit(D("45.05"), D("45"))
    assert not trigger_hit(None, D("90"))
    assert not stop_hit(None, D("45"))


# --- R1 / Addendum A: the expiry ------------------------------------------------------

TUE_15 = date(2026, 12, 15)
TUE_22 = date(2026, 12, 22)
TUE_29 = date(2026, 12, 29)
WEEKLIES = [TUE_15, TUE_22, TUE_29, date(2027, 1, 5)]


def test_an_ordinary_day_trades_the_nearest_weekly(p):
    assert choose_expiry(WEEKLIES, date(2026, 12, 16), p) == TUE_22   # Wednesday
    assert choose_expiry(WEEKLIES, date(2026, 12, 21), p) == TUE_22   # Monday
    assert not is_expiry_day(WEEKLIES, date(2026, 12, 21))


def test_on_the_expiry_day_it_trades_next_weeks_contract(p):
    """Today's contract dies at 15:30 and cannot be held overnight (D4)."""
    assert is_expiry_day(WEEKLIES, TUE_22)
    assert choose_expiry(WEEKLIES, TUE_22, p) == TUE_29


def test_the_expiry_comes_from_the_master_not_from_a_weekday(p):
    """NSE has moved NIFTY's expiry day before; a Thursday expiry works the same."""
    thursdays = [date(2025, 8, 28), date(2025, 9, 4)]
    assert choose_expiry(thursdays, date(2025, 8, 28), p) == date(2025, 9, 4)
    assert choose_expiry(thursdays, date(2025, 8, 26), p) == date(2025, 8, 28)


def test_past_expiries_and_order_are_ignored(p):
    assert choose_expiry(reversed(WEEKLIES), date(2026, 12, 23), p) == TUE_29


def test_no_expiry_to_trade_is_an_error_not_a_guess(p):
    with pytest.raises(RuleError, match="no NIFTY expiry"):
        choose_expiry([TUE_15], date(2026, 12, 16), p)
    with pytest.raises(RuleError, match="no later"):
        choose_expiry([TUE_22], TUE_22, p)


# --- R2: the strike -------------------------------------------------------------------

SPOT = D("26000")


def _chain(prices):
    """{(type, strike): price} -> candidates."""
    return [
        Candidate(security_id=f"{t}{k}", option_type=t, strike=D(k),
                  price=None if v is None else D(v))
        for (t, k), v in prices.items()
    ]


def test_it_picks_the_price_nearest_62_50_within_50_to_75(p):
    chain = _chain({
        ("CE", 26200): "88.00", ("CE", 26300): "64.10", ("CE", 26400): "47.90",
        ("PE", 25700): "71.00", ("PE", 25600): "55.25", ("PE", 25500): "40.00",
    })
    ce = choose_strike(chain, "CE", SPOT, p)
    pe = choose_strike(chain, "PE", SPOT, p)
    assert ce.candidate.strike == D("26300")
    assert [one.strike for one in ce.in_range] == [D("26300")]
    # 71.00 is 8.50 away and 55.25 is 7.25 away: the cheaper one wins.
    assert pe.candidate.strike == D("25600")
    assert {one.strike for one in pe.in_range} == {D("25700"), D("25600")}


def test_the_range_ends_are_inclusive(p):
    assert choose_strike(_chain({("CE", 26500): "50.00"}), "CE", SPOT, p).candidate
    assert choose_strike(_chain({("CE", 26500): "75.00"}), "CE", SPOT, p).candidate
    assert choose_strike(_chain({("CE", 26500): "49.95"}), "CE", SPOT, p).candidate is None
    assert choose_strike(_chain({("CE", 26500): "75.05"}), "CE", SPOT, p).candidate is None


def test_a_tie_goes_to_the_strike_nearer_the_money_whatever_the_chain_order(p):
    prices = {("CE", 26400): "60.00", ("CE", 26300): "65.00"}   # both 2.50 away
    forward = choose_strike(_chain(prices), "CE", SPOT, p)
    backward = choose_strike(list(reversed(_chain(prices))), "CE", SPOT, p)
    assert forward.candidate.strike == backward.candidate.strike == D("26300")


def test_nothing_in_range_means_no_trade_on_that_side_with_a_reason(p):
    chain = _chain({("CE", 26100): "120.00", ("CE", 26800): "12.00",
                    ("PE", 25600): "60.00", ("CE", 26500): None})
    choice = choose_strike(chain, "CE", SPOT, p)
    assert choice.candidate is None and choice.in_range == []
    assert "No CE priced Rs 50-75" in choice.reason
    assert "2 priced of 3" in choice.reason
    # The other side is decided on its own.
    assert choose_strike(chain, "PE", SPOT, p).candidate.strike == D("25600")


def test_an_unpriced_or_zero_priced_option_is_never_chosen(p):
    chain = _chain({("CE", 26300): None, ("CE", 26350): "0"})
    assert choose_strike(chain, "CE", SPOT, p).candidate is None


# --- D5: lots ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "equity, lots",
    [
        ("300000", 6),       # the start
        ("299999.99", 5),    # any loss cuts a lot
        ("250000", 5),
        ("149999", 2),
        ("50000", 1),
        ("49999.99", 0),     # below one lot's capital: no trade
        ("0", 0),
        ("-1000", 0),
        ("450000", 6),       # never raised after profits
        ("10000000", 6),
    ],
)
def test_lots_are_one_per_50k_of_equity_never_above_six(p, equity, lots):
    assert lots_for(D(equity), p) == lots


def test_an_equity_the_balance_withholds_sizes_to_zero_not_to_a_guess(p):
    assert lots_for(None, p) == 0


# --- the state machine ---------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        [S.ARMED, S.FILLING, S.FILLED, S.STOPPED],
        [S.ARMED, S.FILLING, S.FILLED, S.EXITED],
        [S.ARMED, S.FILLING, S.FILLED, S.EXITED_LATE],
        [S.ARMED, S.FILLING, S.FILLED, S.NOT_HELD],
        [S.ARMED, S.FILLING, S.FILLED, S.FAILED, S.FAILED, S.EXITED_LATE],
        [S.ARMED, S.FILLING, S.FILLED, S.FAILED, S.STOPPED],
        [S.ARMED, S.FILLING, S.NOT_ENTERED],
        [S.ARMED, S.NOT_ENTERED],
        [S.ARMED, S.NOT_TRIGGERED],
    ],
)
def test_every_path_in_the_plan_is_allowed(path):
    S.check_initial(path[0])
    for current, new in zip(path, path[1:]):
        S.check_transition(current, new)


def test_R6_nothing_ever_returns_to_ARMED():
    """No re-entry after a stop, and no second trigger the same day."""
    for state in S.STATES:
        assert S.ARMED not in S.TRANSITIONS[state], state


def test_every_terminal_state_is_final():
    for state in S.TERMINAL:
        for new in S.STATES:
            with pytest.raises(S.IllegalTransition):
                S.check_transition(state, new)


@pytest.mark.parametrize(
    "current, new",
    [
        (S.ARMED, S.FILLED),        # a fill nobody sent
        (S.ARMED, S.STOPPED),
        (S.FILLING, S.STOPPED),
        (S.FILLING, S.NOT_TRIGGERED),
        (S.FILLED, S.NOT_TRIGGERED),
        (S.FILLED, S.FILLING),
        (S.STOPPED, S.ARMED),
        (S.NOT_TRIGGERED, S.FILLING),
    ],
)
def test_an_illegal_transition_is_refused_with_what_is_allowed(current, new):
    with pytest.raises(S.IllegalTransition) as info:
        S.check_transition(current, new)
    assert current in str(info.value) and new in str(info.value)


def test_a_leg_starts_armed_or_as_a_mark_outcome_and_nothing_else():
    for state in (S.ARMED, S.NO_STRIKE, S.NO_SESSION, S.NO_CAPITAL, S.MARK_FAILED):
        S.check_initial(state)
    for state in (S.FILLING, S.FILLED, S.STOPPED, S.EXITED):
        with pytest.raises(S.IllegalTransition):
            S.check_initial(state)


def test_unknown_states_are_refused():
    with pytest.raises(S.IllegalTransition):
        S.check_transition("BOUGHT", S.FILLED)
    with pytest.raises(S.IllegalTransition):
        S.check_transition(S.ARMED, "BOUGHT")


def test_open_watching_and_terminal_partition_the_states():
    groups = [S.MARK_TERMINAL, S.WATCHING, S.OPEN, S.ENDED]
    assert set().union(*groups) == S.STATES
    assert sum(len(g) for g in groups) == len(S.STATES)
