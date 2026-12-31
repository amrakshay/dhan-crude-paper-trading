"""One option chart: closed candles from Dhan, plus the candle in progress built from live prices.

Only the closed candles decide alerts. The moving part is for the eye and is replaced as soon as
Dhan's own bars for that candle arrive.
"""
from __future__ import annotations

import datetime as dt

import numpy as np

from .rule import CANDLE, OPEN, SMMA_LEN


def bucket(now: dt.datetime) -> dt.datetime:
    """Start of the 3-minute candle that `now` falls in."""
    start = dt.datetime.combine(now.date(), OPEN, now.tzinfo)
    return start + CANDLE * int((now - start) // CANDLE)


class Chart:
    def __init__(self, sid: int):
        self.sid = sid
        self.rows: list[dict] = []               # closed candles of today, as rule.compute gives them
        self.live: list[dict] = []               # newer ones made of live prices; the last is still moving
        self.price: float | None = None

    def set(self, rows: list[dict], target: dt.datetime):
        """Dhan's candles after a check. A candle newer than `target` is unfinished: it only starts the live one."""
        self.rows = [r for r in rows if r["t"] <= target]
        keep = {c["t"]: c for c in self.live if c["t"] > target}
        for r in rows:
            if r["t"] > target:
                c = keep.setdefault(r["t"], {k: r[k] for k in ("t", "open", "high", "low", "close", "vol")})
                c.update(open=r["open"], high=max(c["high"], r["high"]), low=min(c["low"], r["low"]),
                         vol=max(c["vol"], r["vol"]))
        self.live = [keep[t] for t in sorted(keep)]
        if self.price is None and rows:
            self.price = float(rows[-1]["close"])

    def tick(self, now: dt.datetime, price: float, day_volume: float):
        self.price = price
        t = bucket(now)
        if not self.live or self.live[-1]["t"] < t:
            self.live.append({"t": t, "open": price, "high": price, "low": price, "close": price, "vol": 0.0})
        c = self.live[-1]
        c["high"], c["low"], c["close"] = max(c["high"], price), min(c["low"], price), price
        before = sum(r["vol"] for r in self.rows) + sum(r["vol"] for r in self.live[:-1])
        if self.rows or t.time() == OPEN:         # else the day's volume holds candles not loaded yet
            c["vol"] = max(c["vol"], day_volume - before)

    def series(self) -> list[dict]:
        """Closed candles, then the live ones with their SMMA and VWAP so far."""
        out = list(self.rows)
        s = self.rows[-1]["smma"] if self.rows else np.nan
        pv, vv = (self.rows[-1]["pv"], self.rows[-1]["vv"]) if self.rows else (0.0, 0.0)
        for c in self.live:
            s = (s * (SMMA_LEN - 1) + c["close"]) / SMMA_LEN
            pv += (c["high"] + c["low"] + c["close"]) / 3 * c["vol"]
            vv += c["vol"]
            out.append({**c, "smma": s, "vwap": pv / vv if vv > 0 else np.nan, "st": None, "live": True})
        return out
