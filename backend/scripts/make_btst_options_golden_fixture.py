"""Build the BTST Options parity fixture from the research experiment.

Reads (read-only) the experiment `experiments/sanket-btst-momentum`: its own
`backtest.py` loader for the Dhan 5-minute NIFTY weekly option bars, and its
headline trade log `out/trades_devx_pess.json` (dev period, expiry days on
next week's contract -- decision D4 -- pessimistic fills). Writes
`tests/fixtures/btst_options_golden.json`: for ~35 (day, side) pairs, the
09:15-bar closes every strike offered, NIFTY's spot, the chosen strike's bars
for the day and the next morning, and what the backtest decided.

`tests/test_btst_options_parity.py` replays those bars through the LIVE rules
(`src/btst_options/services/replay.py`) and asserts the same decisions. A
change to a rule goes into the experiment first, is re-measured, then this
script is re-run -- the same discipline as the VCP golden fixture.

    CONFIG_PATH=conf .venv/bin/python scripts/make_btst_options_golden_fixture.py \\
        --experiment ../experiments/sanket-btst-momentum
"""
import argparse
import json
import sys
from pathlib import Path

# (reason, how many). Spread across the period by taking every k-th.
WANT_TRADES = {
    "exit_0925": 10, "stop_same_day": 8, "stop_next_morning": 5, "stop_gap_open": 2,
}
WANT_EXPIRY_DAY_TRADES = 4
WANT_SKIPS = {"no_trigger": 6, "beyond": 2, "none": 2}


def _spread(rows, n):
    if len(rows) <= n:
        return rows
    step = len(rows) / n
    return [rows[int(i * step)] for i in range(n)]


def _bars(series, times):
    return [[m, *series[m][:4], bool(series[m][4])] for m in times if m in series]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--experiment", required=True, type=Path)
    ap.add_argument("--out", type=Path,
                    default=Path(__file__).resolve().parent.parent / "tests/fixtures/btst_options_golden.json")
    args = ap.parse_args(argv)
    exp = args.experiment.resolve()
    sys.path.insert(0, str(exp))
    import backtest as bt  # the experiment's own loader, unmodified

    log = json.load(open(exp / "out/trades_devx_pess.json"))
    trades = [t for t in log["trades"] if "flags" not in t or not t["flags"]]
    chosen = []
    plain = [t for t in trades if not t["expiry_day"]]
    for reason, n in WANT_TRADES.items():
        chosen += _spread([t for t in plain if t["reason"] == reason], n)
    chosen += _spread([t for t in trades if t["expiry_day"] and t["reason"] == "exit_0925"],
                      WANT_EXPIRY_DAY_TRADES)
    # A day both sides traded.
    by_day = {}
    for t in plain:
        by_day.setdefault(t["day"], []).append(t)
    both = next(pair for day, pair in sorted(by_day.items()) if len(pair) == 2)
    chosen += [t for t in both if t not in chosen]
    skips = []
    for kind, n in WANT_SKIPS.items():
        skips += _spread([s for s in log["skips"] if s.get("skip") == kind], n)

    days = bt.all_days()
    records = []

    def day_bars(day, expiry_day):
        return bt.load_day(day, bt.NEXT) if expiry_day else days[day]

    for t in sorted(chosen, key=lambda x: (x["day"], x["side"])):
        today = day_bars(t["day"], t["expiry_day"])
        nday = days[t["exit_day"]] if t["exit_day"] != t["day"] else None
        side, k = t["side"], t["strike"]
        records.append({
            "day": t["day"], "side": side, "expiry_day": t["expiry_day"],
            "spot": today["spot"].get("09:15"),
            "candidates": sorted([kk, b["09:15"][3]] for kk, b in today[side].items() if "09:15" in b),
            "bars": _bars(today[side][k], bt.SESSION),
            "next_day": t["exit_day"] if nday else None,
            "next_bars": _bars(nday[side].get(k, {}), ["09:15", "09:20"]) if nday else [],
            "expected": {key: t[key] for key in (
                "strike", "mark", "trigger", "entry_time", "entry", "stop",
                "exit_day", "exit_time", "exit", "reason")},
        })
    import sqlite3

    conn = sqlite3.connect(f"file:{bt.DB}?mode=ro", uri=True)
    meta = bt.bhav_meta(conn, sorted({s["day"] for s in skips}))
    for s in skips:
        expiry_day = meta[s["day"]][0] == s["day"]
        today = day_bars(s["day"], expiry_day)
        side = s["side"]
        rec = {
            "day": s["day"], "side": side, "expiry_day": expiry_day,
            "spot": today["spot"].get("09:15"),
            "candidates": sorted([kk, b["09:15"][3]] for kk, b in today[side].items() if "09:15" in b),
            "bars": _bars(today[side][s["strike"]], bt.SESSION) if s.get("strike") else [],
            "next_day": None, "next_bars": [],
            "expected": {"skip": s["skip"], "strike": s.get("strike"),
                         "mark": s.get("mark"), "trigger": s.get("trigger")},
        }
        records.append(rec)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({
        "source": "experiments/sanket-btst-momentum out/trades_devx_pess.json",
        "note": "Bars: [hh:mm, open, high, low, close, clean]. A bar is clean when NIFTY's own "
                "5-min high and low round to the labelled ATM (the experiment's P12); only a "
                "clean bar's open/high/low are used.",
        "records": records,
    }, indent=1))
    print(f"wrote {len(records)} records to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
