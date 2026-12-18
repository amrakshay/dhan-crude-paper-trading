"""BTST Options (Sanket), Phase 5: the live rules reproduce the backtest.

`tests/fixtures/btst_options_golden.json` was produced by
`scripts/make_btst_options_golden_fixture.py` from the research experiment's
own bars and its headline trade log (dev period, expiry days on next week's
contract, pessimistic fills). 40 (day, side) pairs: every exit kind, expiry
days, a day both sides traded, untriggered marks and days with nothing in the
range.

What is pinned: the strike and the 09:20 price chosen, the trigger, the bar
the trigger fired in, the stop level, which exit happened, when, and at what
price under the backtest's own fill convention. What is NOT: the live fill,
which pays the book's far side (see `replay.py`).
"""
import json
from decimal import Decimal
from pathlib import Path

import pytest

from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.replay import replay
from src.strategies.services.strategy_registry import get_strategy_registry

FIXTURE = json.loads((Path(__file__).parent / "fixtures/btst_options_golden.json").read_text())
RECORDS = FIXTURE["records"]


def _parameters():
    return BtstOptionsParameters.from_definition(get_strategy_registry().require("nse-btst-options"))


def _run(record):
    return replay(
        side=record["side"], candidates=record["candidates"], spot=record["spot"],
        bars=[tuple(b) for b in record["bars"]], next_day=record["next_day"],
        next_bars=[tuple(b) for b in record["next_bars"]], day=record["day"],
        parameters=_parameters(),
    )


def _money(x):
    return Decimal(str(x)).quantize(Decimal("0.01"))


def test_the_fixture_covers_every_outcome_the_backtest_produced():
    reasons = {r["expected"].get("reason") or r["expected"]["skip"] for r in RECORDS}
    assert {"exit_0925", "stop_same_day", "stop_next_morning", "stop_gap_open",
            "no_trigger", "beyond", "none"} <= reasons
    assert any(r["expiry_day"] for r in RECORDS)
    days = [r["day"] for r in RECORDS if "reason" in r["expected"]]
    assert any(days.count(d) == 2 for d in days), "a day both sides traded"


@pytest.mark.parametrize("record", [r for r in RECORDS if "reason" in r["expected"]],
                         ids=lambda r: f"{r['day']}-{r['side']}-{r['expected']['reason']}")
def test_a_traded_day_replays_to_the_same_trade(record):
    want, got = record["expected"], _run(record)
    assert got.strike == Decimal(str(want["strike"]))
    assert got.mark == _money(want["mark"])
    assert got.trigger == _money(want["trigger"])
    assert got.entry_time == want["entry_time"]
    assert got.entry == _money(want["entry"])
    assert got.stop == _money(want["stop"])
    assert got.reason == want["reason"]
    assert (got.exit_day, got.exit_time) == (want["exit_day"], want["exit_time"])
    assert got.exit == _money(want["exit"])
    assert got.state == (S.EXITED if want["reason"] == "exit_0925" else S.STOPPED)


@pytest.mark.parametrize("record", [r for r in RECORDS if "skip" in r["expected"]],
                         ids=lambda r: f"{r['day']}-{r['side']}-{r['expected']['skip']}")
def test_a_skipped_day_replays_to_the_same_non_trade(record):
    want, got = record["expected"], _run(record)
    if want["skip"] == "no_trigger":
        assert got.state == S.NOT_TRIGGERED
        assert got.strike == Decimal(str(want["strike"])) and got.mark == _money(want["mark"])
        assert got.trigger == _money(want["trigger"])
    else:
        # 'beyond' and 'none' both mean nothing was priced in the range the
        # experiment's 21-strike grid could see. Live reads the WHOLE chain, so
        # 'beyond' may arm live where the backtest could not look: recorded as
        # a known difference, asserted only on what the grid shows.
        assert got.state == S.NO_STRIKE
