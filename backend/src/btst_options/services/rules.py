"""Sanket's rules as pure functions. No I/O, no clock, no database.

Everything the live jobs decide goes through here, so the same functions can be
fed a historical day (Phase 5's parity test) and give the backtest's answer.
BTST_OPTIONS_PLAN.md section 2 is the specification; the R- and P-numbers
below point at it and at the experiment's pre-registration
(experiments/sanket-btst-momentum/README.md).

All prices and money are `Decimal`. A float never enters.
"""
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Iterable, List, Optional, Sequence

from src.btst_options.services.btst_options_parameters import (
    EXPIRY_DAY_NEXT_WEEKLY,
    BtstOptionsParameters,
)

CALL = "CE"
PUT = "PE"
SIDES = (CALL, PUT)

# NSE index options trade in 5-paisa ticks.
DEFAULT_TICK = Decimal("0.05")


class RuleError(Exception):
    """A rule cannot be applied to these inputs, and says why."""


# --- ticks ---------------------------------------------------------------------


def _tick(tick: Optional[Decimal]) -> Decimal:
    tick = Decimal(str(tick)) if tick is not None else DEFAULT_TICK
    if tick <= 0:
        raise RuleError(f"tick size must be positive, got {tick}")
    return tick


def round_up_to_tick(price: Decimal, tick: Optional[Decimal] = None) -> Decimal:
    """The smallest tick at or above `price` (P2: a buy-stop never fires early)."""
    step = _tick(tick)
    return ((Decimal(price) / step).to_integral_value(rounding=ROUND_CEILING) * step).quantize(step)


def round_down_to_tick(price: Decimal, tick: Optional[Decimal] = None) -> Decimal:
    """The largest tick at or below `price` (P3: a stop never fires early)."""
    step = _tick(tick)
    return ((Decimal(price) / step).to_integral_value(rounding=ROUND_FLOOR) * step).quantize(step)


def trigger_price(mark: Decimal, parameters: BtstOptionsParameters,
                  tick: Optional[Decimal] = None) -> Decimal:
    """R3: 1.5 x the 09:20 price, rounded UP to the tick."""
    return round_up_to_tick(Decimal(mark) * parameters.trigger_multiple, tick)


def stop_price(fill: Decimal, parameters: BtstOptionsParameters,
               tick: Optional[Decimal] = None) -> Decimal:
    """R4: half the ACTUAL fill, rounded DOWN to the tick.

    The fill, not the trigger. A market order that walks the book fills above
    the trigger; the stop is a percentage of what was paid.
    """
    return round_down_to_tick(Decimal(fill) * parameters.stop_fraction, tick)


def trigger_hit(ltp: Optional[Decimal], trigger: Decimal) -> bool:
    """A buy-stop fires when the last trade is AT or above it. No price, no fire."""
    return ltp is not None and Decimal(ltp) >= Decimal(trigger)


def stop_hit(ltp: Optional[Decimal], stop: Decimal) -> bool:
    """A stop fires when the last trade is AT or below it. No price, no fire."""
    return ltp is not None and Decimal(ltp) <= Decimal(stop)


# --- R1 / Addendum A: which expiry ------------------------------------------------


def choose_expiry(expiries: Iterable[date], today: date,
                  parameters: BtstOptionsParameters) -> date:
    """The weekly to trade today.

    The nearest expiry on or after today; but if THAT is today, the contract
    dies at 15:30 and cannot be held overnight, so the next one (Addendum A,
    decision D4). Expiries come from the instrument master, never from a
    weekday: NSE has moved NIFTY's expiry day before and will again.
    """
    upcoming = sorted({one for one in expiries if one >= today})
    if not upcoming:
        raise RuleError(f"no {parameters.underlying} expiry on or after {today}")
    if upcoming[0] != today:
        return upcoming[0]
    if parameters.expiry_day != EXPIRY_DAY_NEXT_WEEKLY:  # pragma: no cover - refused at load
        raise RuleError(f"unknown expiry-day rule {parameters.expiry_day!r}")
    if len(upcoming) < 2:
        raise RuleError(
            f"today ({today}) is an expiry day and no later "
            f"{parameters.underlying} expiry is in the instrument master"
        )
    return upcoming[1]


def is_expiry_day(expiries: Iterable[date], today: date) -> bool:
    return today in set(expiries)


# --- R2: which strike ---------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """One option of the chain at the 09:20 mark."""

    security_id: str
    option_type: str          # CE / PE
    strike: Decimal
    price: Optional[Decimal]  # last traded price at the mark; None if it has none


@dataclass(frozen=True)
class Choice:
    candidate: Optional[Candidate]
    in_range: List[Candidate]
    reason: str


def choose_strike(candidates: Sequence[Candidate], option_type: str, spot: Optional[Decimal],
                  parameters: BtstOptionsParameters) -> Choice:
    """R2: on one side, the option whose price is closest to the target within range.

    Ties go to the strike nearer the money (the experiment's rule), then to the
    lower strike, so the answer never depends on the order the chain arrived in.
    Nothing in range is a real outcome -- no trade on that side today -- and
    the reason says so.
    """
    if option_type not in SIDES:
        raise RuleError(f"option type must be CE or PE, got {option_type!r}")
    side = [one for one in candidates if one.option_type == option_type]
    priced = [one for one in side if one.price is not None and one.price > 0]
    in_range = [
        one for one in priced
        if parameters.premium_min <= one.price <= parameters.premium_max
    ]
    if not in_range:
        return Choice(
            None, [],
            f"No {option_type} priced Rs {parameters.premium_min}-{parameters.premium_max} "
            f"at the mark ({len(priced)} priced of {len(side)} in the chain)",
        )

    def key(one: Candidate):
        distance = abs(one.price - parameters.premium_target)
        moneyness = abs(one.strike - Decimal(spot)) if spot is not None else Decimal(0)
        return (distance, moneyness, one.strike)

    chosen = min(in_range, key=key)
    return Choice(
        chosen, in_range,
        f"{option_type} {chosen.strike} at Rs {chosen.price}: nearest Rs "
        f"{parameters.premium_target} of {len(in_range)} in range",
    )


# --- D5: how many lots ---------------------------------------------------------------


def lots_for(equity: Optional[Decimal], parameters: BtstOptionsParameters) -> int:
    """Rs 50,000 per lot of current equity, never more than `max_lots`.

    Cut after losses, never raised after profits: the cap is the starting size.
    Equity is what `BalanceService` reports; an equity it withholds (an
    unmarked position) is None, and None sizes to zero rather than to a guess.
    """
    if equity is None or Decimal(equity) <= 0:
        return 0
    lots = int(Decimal(equity) // parameters.capital_per_lot)
    return max(0, min(parameters.max_lots, lots))
