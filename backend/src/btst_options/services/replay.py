"""The LIVE rules, driven over historical 5-minute bars instead of the feed.

Exists for one purpose: `tests/test_btst_options_parity.py` replays the
research backtest's own bars through it and asserts the same decisions, so a
divergence between what was measured and what trades is a failing test, not
a surprise in the P&L. It calls the very functions the marker and the watcher
call -- `choose_strike`, `trigger_price`, `trigger_hit`, `stop_price`,
`stop_hit` -- and walks the leg through `leg_states`, so it cannot drift from
them without failing.

**How a bar becomes a price path.** A CLEAN bar (the experiment's P12: NIFTY's
own 5-min high and low both round to the strike's ATM) is the path
open -> high -> low -> close: high before low, which is the pessimistic order
for a long -- it lets a trigger fill and THEN the stop, in the same bar. A
contaminated bar is its close alone, as the backtest reads it.

**How a crossing fills.** If the FIRST point of a bar is already through the
level, that point is the fill (a gap). Otherwise the level itself is (the
price passed through it). This is a stop order's fill, which is what the
backtest assumes. THE LIVE STRATEGY DOES NOT FILL THERE: it sends a MARKET
order when the LTP crosses and pays the far side of the book, so live fills
are worse by the spread and by any jump between ticks. The parity test pins
the DECISIONS (strike, mark, trigger, which bar, which exit, the stop level);
the fill gap is the thing the Performance tab measures, not hides.
"""
from dataclasses import dataclass, field
from decimal import Decimal
from typing import List, Optional, Sequence, Tuple

from src.btst_options.services import leg_states as S
from src.btst_options.services import rules
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters

Bar = Tuple[str, float, float, float, float, bool]   # hh:mm, o, h, l, c, clean


@dataclass
class ReplayResult:
    state: str
    strike: Optional[Decimal] = None
    mark: Optional[Decimal] = None
    trigger: Optional[Decimal] = None
    entry_time: Optional[str] = None
    entry: Optional[Decimal] = None
    stop: Optional[Decimal] = None
    exit_day: Optional[str] = None
    exit_time: Optional[str] = None
    exit: Optional[Decimal] = None
    reason: str = ""
    states: List[str] = field(default_factory=list)


def _d(x) -> Decimal:
    return Decimal(str(x))


def _points(bar: Bar):
    _, o, h, l, c, clean = bar
    return [_d(o), _d(h), _d(l), _d(c)] if clean else [_d(c)]


def replay(
    *,
    side: str,
    candidates: Sequence[Tuple[float, float]],
    spot: Optional[float],
    bars: Sequence[Bar],
    next_day: Optional[str],
    next_bars: Sequence[Bar],
    day: str,
    parameters: BtstOptionsParameters,
    tick: Decimal = rules.DEFAULT_TICK,
) -> ReplayResult:
    states = [S.ARMED]

    def move(to):
        S.check_transition(states[-1], to)
        states.append(to)

    pool = [rules.Candidate(security_id=str(k), option_type=side, strike=_d(k), price=_d(p))
            for k, p in candidates if p and p > 0]
    choice = rules.choose_strike(pool, side, _d(spot) if spot else None, parameters)
    if not choice.in_range:
        return ReplayResult(state=S.NO_STRIKE, reason=choice.reason, states=[S.NO_STRIKE])
    mark = choice.candidate.price
    trigger = rules.trigger_price(mark, parameters, tick)
    result = ReplayResult(state=S.ARMED, strike=choice.candidate.strike, mark=mark,
                          trigger=trigger, states=states)

    mark_minute = parameters.mark_at.strftime("%H:%M")
    entered_at = None
    for index, bar in enumerate(bars):
        if bar[0] < mark_minute:
            continue
        points = _points(bar)
        for i, ltp in enumerate(points):
            if entered_at is None:
                if rules.trigger_hit(ltp, trigger):
                    move(S.FILLING)
                    move(S.FILLED)
                    fill = ltp if i == 0 else trigger
                    result.entry, result.entry_time = fill, bar[0]
                    result.stop = rules.stop_price(fill, parameters, tick)
                    entered_at = (index, i)
                continue
            if rules.stop_hit(ltp, result.stop):
                move(S.STOPPED)
                result.exit = ltp if i == 0 else result.stop
                result.exit_day, result.exit_time = day, bar[0]
                result.reason = "stop_same_bar" if entered_at[0] == index else "stop_same_day"
                result.state = S.STOPPED
                return result
    if entered_at is None:
        move(S.NOT_TRIGGERED)
        result.state, result.reason = S.NOT_TRIGGERED, "no_trigger"
        return result

    exit_minute = parameters.exit_at.strftime("%H:%M")
    last_close = None
    for bar in next_bars:
        if bar[0] >= exit_minute:
            break
        for i, ltp in enumerate(_points(bar)):
            if rules.stop_hit(ltp, result.stop):
                move(S.STOPPED)
                result.exit = ltp if i == 0 else result.stop
                result.exit_day, result.exit_time = next_day, bar[0]
                gap = bar[0] == "09:15" and i == 0 and bar[5] and ltp <= result.stop
                result.reason = "stop_gap_open" if gap else "stop_next_morning"
                result.state = S.STOPPED
                return result
        last_close = bar
    # R5: the price AT the exit time is the close of the bar ending then.
    if last_close is None or last_close[0] != _minus5(exit_minute):
        result.reason = "no_exit_price"
        return result
    move(S.EXITED)
    result.state = S.EXITED
    result.exit, result.exit_day, result.exit_time = _d(last_close[4]), next_day, exit_minute
    result.reason = "exit_0925"
    return result


def _minus5(hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    m -= 5
    if m < 0:
        h, m = h - 1, m + 60
    return f"{h:02d}:{m:02d}"
