"""The signal rule and the messages. Pure calculation: no network, no files, no clock.

Same rule as nifty_option_alerts.py, for several indices. Everything is decided on CLOSED
3-minute candles of an option's own chart, and only upwards, because the user buys options:
  CROSS       the 17 SMMA goes from below the VWAP to above it
  BREAK       one candle opens below both lines and closes above both
  SUPERTREND  (10, 3) is positive; if it was negative at a cross and turns positive within
              3 candles, that is a second alert. On its own it never alerts.
"""
from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass

import numpy as np

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
OPEN = dt.time(9, 15)
CLOSE = dt.time(15, 30)              # Dhan also serves bars after 15:30; they are dropped
LAST_CANDLE = dt.time(15, 27)        # the 15:27 candle closes at 15:30
CANDLE = dt.timedelta(minutes=3)
SMMA_LEN = 17
WINDOW = 3                           # Supertrend may turn up to 3 candles after the cross


@dataclass(frozen=True)
class Index:
    name: str
    spot_id: int                     # Dhan id of the index itself (segment IDX_I)
    exch: str                        # NSE or BSE, as in Dhan's contract list
    seg: str                         # segment of its options
    step: int                        # usual strike interval, if the contract list cannot tell


INDICES = {x.name: x for x in (Index("NIFTY", 13, "NSE", "NSE_FNO", 50),
                               Index("BANKNIFTY", 25, "NSE", "NSE_FNO", 100),
                               Index("SENSEX", 51, "BSE", "BSE_FNO", 100))}


def minutes(payload: dict, last_day: dt.date | None = None) -> dict:
    """epoch -> (o, h, l, c, v), session minutes only (09:15 <= t < 15:30), up to `last_day`."""
    ts = payload.get("timestamp") or []
    o, h, l, c = (payload.get(k) or [] for k in ("open", "high", "low", "close"))
    v = payload.get("volume") or [0] * len(ts)
    out = {}
    for i, t in enumerate(ts):
        if None in (o[i], h[i], l[i], c[i]):
            continue
        at = dt.datetime.fromtimestamp(int(t), IST)
        if OPEN <= at.time() < CLOSE and (last_day is None or at.date() <= last_day):
            out[int(t)] = (o[i], h[i], l[i], c[i], v[i] or 0)
    return out


# ---------------------------------------------------------------- indicators (as TradingView computes them)
def sma(x: np.ndarray, n: int) -> np.ndarray:
    out = np.full(len(x), np.nan)
    for i in range(n - 1, len(x)):
        w = x[i - n + 1:i + 1]
        if not np.isnan(w).any():
            out[i] = w.mean()
    return out


def _recursive(x: np.ndarray, n: int, alpha: float) -> np.ndarray:
    """ta.rma / ta.ema: NaN until the first full window, seeded with its SMA."""
    s = sma(x, n)
    out = np.full(len(x), np.nan)
    prev = np.nan
    for i in range(len(x)):
        if np.isnan(prev):
            prev = s[i]
        elif not np.isnan(x[i]):
            prev = alpha * x[i] + (1 - alpha) * prev
        out[i] = prev
    return out


def rma(x, n):
    return _recursive(np.asarray(x, float), n, 1.0 / n)


def smma(src: np.ndarray, n: int = 17) -> np.ndarray:
    """The script's SMMA: SMA-seeded, then (prev*(n-1)+src)/n -- same as ta.rma."""
    return rma(src, n)


def supertrend(high, low, close, factor: float = 3.0, period: int = 10):
    """ta.supertrend(factor, period) -> (line, direction); direction -1 = UP (green)."""
    n = len(close)
    prev_close = np.r_[np.nan, close[:-1]]
    tr = np.where(np.isnan(prev_close), high - low,
                  np.maximum.reduce([high - low, np.abs(high - prev_close), np.abs(low - prev_close)]))
    atr = rma(tr, period)
    src = (high + low) / 2.0
    up_raw = src + factor * atr
    lo_raw = src - factor * atr
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    line = np.full(n, np.nan)
    direction = np.full(n, np.nan)
    for i in range(n):
        pl = 0.0 if i == 0 or np.isnan(lower[i - 1]) else lower[i - 1]   # nz()
        pu = 0.0 if i == 0 or np.isnan(upper[i - 1]) else upper[i - 1]
        pc = close[i - 1] if i else np.nan
        lower[i] = lo_raw[i] if (lo_raw[i] > pl or pc < pl) else pl
        upper[i] = up_raw[i] if (up_raw[i] < pu or pc > pu) else pu
        if i == 0 or np.isnan(atr[i - 1]):
            d = 1
        elif line[i - 1] == pu:
            d = -1 if close[i] > upper[i] else 1
        else:
            d = 1 if close[i] < lower[i] else -1
        direction[i] = d
        line[i] = lower[i] if d == -1 else upper[i]
    return line, direction


# ---------------------------------------------------------------- candles and signals
def candles(m: dict):
    """09:15-anchored 3-min candles labelled by START time: (start, o, h, l, c, vol, last_minute)."""
    buckets: dict[dt.datetime, list] = {}
    for t in sorted(m):
        ts = dt.datetime.fromtimestamp(t, IST)
        start = ts.replace(hour=9, minute=15, second=0, microsecond=0)
        k = start + dt.timedelta(minutes=3 * ((ts - start).seconds // 180))
        o, h, l, c, v = m[t]
        b = buckets.get(k)
        if b is None:
            buckets[k] = [o, h, l, c, float(v), ts]
        else:
            b[1], b[2], b[3], b[4], b[5] = max(b[1], h), min(b[2], l), c, b[4] + float(v), ts
    return [(k, *v) for k, v in sorted(buckets.items())]


def compute(rows, day: dt.date):
    """Today's candles with SMMA / Supertrend warmed up on earlier days, VWAP reset per session."""
    if not rows:
        return []
    o, h, l, c, v = (np.array([r[i] for r in rows], float) for i in (1, 2, 3, 4, 5))
    s17 = smma(c, 17)
    _, d = supertrend(h, l, c, 3.0, 10)
    today = [i for i, r in enumerate(rows) if r[0].date() == day]
    if not today:
        return []
    t0 = today[0]
    hlc3 = (h + l + c) / 3
    pv, vv = np.cumsum((hlc3 * v)[t0:]), np.cumsum(v[t0:])
    vw = np.where(vv > 0, pv / np.where(vv > 0, vv, 1), np.nan)
    return [{"t": rows[i][0], "last_min": rows[i][6], "open": o[i], "high": h[i], "low": l[i],
             "close": c[i], "vol": v[i], "smma": s17[i], "vwap": vw[j], "pv": pv[j], "vv": vv[j],
             "st": int(d[i])}   # st -1 = positive
            for j, i in enumerate(today)]


def events(day_rows):
    """The option getting STRONGER: upward crosses, upward breaks, Supertrend catch-ups."""
    alerts, pending = [], []     # pending: crosses waiting for Supertrend to turn positive
    for k in range(1, len(day_rows)):
        r, p = day_rows[k], day_rows[k - 1]
        if np.isnan(r["vwap"]) or np.isnan(p["vwap"]):
            continue
        cross = r["smma"] > r["vwap"] and p["smma"] <= p["vwap"]
        brk = r["open"] < min(r["smma"], r["vwap"]) and r["close"] > max(r["smma"], r["vwap"])
        if cross or brk:
            green = r["st"] == -1
            flipped = next((n for n in range(0, WINDOW + 1) if k - n >= 1
                            and day_rows[k - n]["st"] == -1 and day_rows[k - n - 1]["st"] != -1), None)
            alerts.append({"kind": "signal", "cross": bool(cross), "break": bool(brk), "row": r,
                           "st_ok": green, "flipped_ago": flipped if green else None})
            if cross and not green:
                pending.append((k, bool(brk)))
        for kc, broke in list(pending):
            if k - kc > WINDOW:
                pending.remove((kc, broke))
            elif k > kc and r["st"] == -1:
                alerts.append({"kind": "catchup", "row": r, "after": k - kc, "cross": True, "break": broke,
                               "st_ok": True, "cross_t": day_rows[kc]["t"], "still": bool(r["smma"] > r["vwap"])})
                pending.remove((kc, broke))
    return alerts


def met(a: dict) -> int:
    """How many of the 3 conditions. A catch-up counts what its cross candle had, plus Supertrend."""
    return int(a["cross"]) + int(a["break"]) + int(a["st_ok"])


# ---------------------------------------------------------------- strikes
def step_near(strikes, spot: float, default: int) -> int:
    """The strike interval around the spot, from the listed strikes (it can be wider far away)."""
    near = sorted(k for k in strikes if abs(k - spot) <= 0.02 * spot)
    gaps = Counter(b - a for a, b in zip(near, near[1:]))
    return gaps.most_common(1)[0][0] if gaps else default


def bracket(spot: float, step: int, width: int) -> tuple[int, list[int]]:
    atm = int(round(spot / step) * step)
    return atm, [atm + step * i for i in range(-width, width + 1)]


def label(strike: int, typ: str, atm: int, step: int) -> str:
    n = (strike - atm) // step
    if n == 0:
        return "ATM"
    return f"{'OTM' if (n > 0) == (typ == 'CE') else 'ITM'}+{abs(n)}"


def matches(target: dt.datetime, charts: dict, strikes) -> dict:
    """{side: [((strike, typ), alert), ...]} for the candle `target`, inside the bracket."""
    out = {"CE": [], "PE": []}
    for typ in ("CE", "PE"):
        for strike in strikes:
            rows = [r for r in charts.get((strike, typ)) or [] if r["t"] <= target]
            out[typ] += [((strike, typ), a) for a in events(rows) if a["row"]["t"] == target]
    return out


# ---------------------------------------------------------------- message
def text(index: str, target, side, hits, expiry, spot, atm, step) -> str:
    """One message per index, candle and side; one block per strike that matched."""
    exp = dt.date.fromisoformat(expiry).strftime("%d %b")
    blocks = []
    for (strike, typ), a in hits:
        r = a["row"]
        lines = [f"CHART - {index} {strike} {typ} ({exp} expiry, {label(strike, typ, atm, step)})"]
        if a["kind"] == "catchup":
            lines += [f"SUPERTREND - turned POSITIVE {a['after']} candle(s) after the {a['cross_t']:%H:%M} cross",
                      f"LINES - {'still crossed' if a['still'] else 'have crossed BACK since'}"]
        else:
            st = "POSITIVE" if a["st_ok"] else "NEGATIVE"
            if a["st_ok"] and a["flipped_ago"] is not None:
                st += f" (turned {'now' if a['flipped_ago'] == 0 else str(a['flipped_ago']) + ' candle(s) ago'})"
            elif not a["st_ok"] and a["cross"]:
                st += " (against - watch the next 3 candles)"
            lines += ["CROSS - " + ("17SMMA crosses above VWAP" if a["cross"] else
                                    f"NO (17SMMA {'above' if r['smma'] > r['vwap'] else 'below'} VWAP)"),
                      f"SINGLE CANDLE BREAK - {'YES' if a['break'] else 'NO'}", f"SUPERTREND - {st}"]
        lines += [f"CONDITIONS MET - {met(a)} of 3",
                  f"OPTION {r['close']:.2f} | 17SMMA {r['smma']:.2f} | VWAP {r['vwap']:.2f}"]
        blocks.append("\n".join(lines))
    catch = all(a["kind"] == "catchup" for _, a in hits)
    head = (f"{index} - {'BULLISH' if side == 'CE' else 'BEARISH'} TRADE"
            f"{' - SUPERTREND CONFIRMED' if catch else ''}")
    foot = (f"{target:%d %b %H:%M} candle (closed {target + CANDLE:%H:%M}) | "
            f"{index} SPOT {spot:.2f}, ATM {atm}\nSignal only - no order placed")
    return "\n\n".join([head] + blocks + [foot])
