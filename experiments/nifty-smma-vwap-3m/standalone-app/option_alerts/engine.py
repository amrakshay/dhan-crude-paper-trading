"""The engine: checks every enabled index once per candle and keeps a live picture between candles.

Three threads: checks (decides alerts), prices (once a second, for the page only) and a heartbeat that
notices when the computer slept. Alerts depend on the checks alone, so a price problem cannot stop them.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import platform
import threading
import time
from pathlib import Path
from urllib.parse import quote

import psutil
import requests

from . import __version__
from .computer import Awake
from .config import Config, ConfigError
from .dhan import LIMITS, AuthError, DataError, Dhan
from .journal import Journal
from .live import Chart
from .rule import (CANDLE, CLOSE, INDICES, IST, LAST_CANDLE, OPEN, Index, bracket, candles, compute, events, label,
                   matches, met, minutes, step_near, text)
from .telegram import Silent, Telegram

WARMUP_DAYS = 10                              # calendar days of each chart's history for SMMA / Supertrend
SETTLE = dt.timedelta(seconds=20)             # Dhan needs a moment to publish a candle's last minute
NETWORK = (requests.RequestException, DataError, OSError)


class NotReady(Exception):
    """The candle has closed but Dhan has not published all of it yet."""


class Board:
    """What is known about one index."""

    def __init__(self, x: Index):
        self.x = x
        self.spot = self.prev_close = self.atm = self.expiry = None
        self.step, self.strikes = x.step, []
        self.spark: list[tuple] = []          # (candle start, spot close) of today
        self.charts: dict[tuple, Chart] = {}
        self.sigs: dict[tuple, dict] = {}     # what each strike met on the last checked candle
        self.done = self.width = None         # newest candle dealt with, and how many strikes that was for
        self.next_try = 0.0
        self.last: dict = {}                  # facts about the last check, for the Health page
        self.problem = ""
        self.empty = False                    # Dhan has no candles today: a holiday


def newest_closed(now: dt.datetime) -> dt.datetime | None:
    """Start of the newest candle that has closed and had time to be published."""
    start = dt.datetime.combine(now.date(), OPEN, IST)
    k = int((now - start - SETTLE) // CANDLE) - 1
    return None if k < 0 else min(start + CANDLE * k, dt.datetime.combine(now.date(), LAST_CANDLE, IST))


def links(x: Index, strike: int, typ: str, expiry: str, sid: int) -> dict:
    """The same option on TradingView and Dhan. In Dhan's link the ':' must stay a plain ':'."""
    e = dt.date.fromisoformat(expiry)
    root = "BSE:BSX" if x.name == "SENSEX" else f"NSE:{x.name}"
    name = f"{x.name} {e:%d %b} {strike} {'CALL' if typ == 'CE' else 'PUT'}".upper()
    return {"tradingview": "https://www.tradingview.com/chart/?symbol="
                           + quote(f"{root}{e:%y%m%d}{typ[0]}{strike}", safe="") + "&interval=3",
            "dhan": f"https://charts.dhan.co/?symbol={x.exch}D{sid}:{quote(name)}"}


def num(v, digits=2):
    """JSON has no NaN."""
    return None if v is None or not math.isfinite(v) else round(float(v), digits)


class Engine:
    def __init__(self, home: Path, cfg: Config | None = None, clock=lambda: dt.datetime.now(IST), sleep=time.sleep,
                 echo=False, dhan=None, telegram=None, send=True):
        self.data = home / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        self.clock, self.sleep = clock, sleep
        self.log = Journal(self.data / "log.jsonl", clock, echo)
        self.cfg = cfg or Config(home / "config.ini")
        self.dh = dhan or Dhan(self.cfg, self.log, self.data, clock, sleep)
        self.sending = send
        self.awake = Awake()
        self.tg = telegram or (Telegram(self.cfg, self.log, sleep) if send else Silent())
        self.lock = threading.RLock()
        self.wake, self.idle = threading.Event(), threading.Event()
        self.idle.set()                       # cleared during a candle check, so a replay waits its turn
        self.running = False
        self.started_at = clock()
        self.process = psutil.Process()
        self.process.cpu_percent()            # the first call only sets the starting point
        self.day = None
        self.told = False                     # one 'paused' message per outage
        self.gap = True                       # since-the-alert figures may have missed something
        self.gaps: list[dict] = []            # times when the computer slept today
        self.price_at, self.price_ms, self.price_fails = None, None, 0
        self.config_problem = ""
        self.extra: dict[tuple, tuple] = {}   # charts opened for strikes that are not on a board
        self._new_day(clock().date())

    # ------------------------------------------------------------ life
    def start(self):
        """Start the threads and begin watching."""
        self.resume()
        self.tg.start()
        for name, f in (("checks", self._check_loop), ("prices", self._price_loop), ("heartbeat", self._heartbeat)):
            threading.Thread(target=f, name=name, daemon=True).start()

    def resume(self):
        with self.lock:
            self.running, self.gap = True, True
            for b in self.boards.values():
                b.done = None                 # time spent stopped is not a missed check
        self.log.info("app", "watching started")
        self.wake.set()

    def pause(self):
        with self.lock:
            self.running = False
        self.log.info("app", "watching stopped")

    def _new_day(self, day: dt.date):
        with self.lock:
            self.day = day
            self.boards = {n: Board(x) for n, x in INDICES.items()}
            self.alerts: dict[str, dict] = self._load_alerts(day)
            self.gaps, self.extra, self.gap = [], {}, True
            self.times: dict[str, float] = {}     # candle -> seconds its checks took together
            self.missed = 0                       # candles that were never checked while watching

    def settings(self) -> dict:
        try:
            c = self.cfg.load()
            self.config_problem = ""
            self.log.hide(c["dhan"], c["bot"])
            return c
        except (ConfigError, OSError) as e:
            if str(e) != self.config_problem:
                self.config_problem = str(e)
                self.log.error("app", str(e))
            return {"dhan": "", "renew": False, "bot": "", "chat": "", "indices": [], "widths": dict.fromkeys(INDICES, 3)}

    def ready(self) -> bool:
        c = self.settings()
        return bool(c["dhan"] and c["indices"] and (not self.sending or c["bot"] and c["chat"]))

    # ------------------------------------------------------------ checks
    def _check_loop(self):
        while True:
            try:
                wait = self.tick()
            except Exception as e:                                    # noqa: BLE001 - alerts must go on
                self.idle.set()
                self.log.error("app", f"unexpected {type(e).__name__} in the candle check: {e}")
                wait = 20
            self.wake.wait(max(0.2, min(30, wait)))                   # short naps survive computer sleep
            self.wake.clear()

    def tick(self) -> float:
        """Do what is due now; returns how many seconds until there may be more to do."""
        now = self.clock()
        if now.date() != self.day:
            self._new_day(now.date())
        if not self.running or not self.ready():
            return 5
        cfg = self.settings()
        note = self.dh.renew_if_needed()
        if note:
            self.tg.post(note)
        if now.weekday() < 5 and now > dt.datetime.combine(now.date(), CLOSE, IST) + dt.timedelta(minutes=2):
            return self._after_close(cfg)
        target = None if now.weekday() >= 5 else newest_closed(now)
        for n, b in self.boards.items():
            if n not in cfg["indices"]:
                b.done = None
        if target is None:
            try:
                self._preview(cfg)                                    # also has the list ready for the first candle
            except AuthError:
                return 60
            except NETWORK:
                return 20
            if any(self.boards[n].spot is None for n in cfg["indices"]):
                return 2                                              # just opened: the first price is on its way
            if now.weekday() >= 5:
                return 30
            first = dt.datetime.combine(now.date(), OPEN, IST) + CANDLE + SETTLE
            return min(30, (first - now).total_seconds())
        due = [b for n, b in self.boards.items() if n in cfg["indices"]
               and (b.done is None or b.done < target or (b.width and b.width != cfg["widths"][n]))]
        for b in due:
            if b.next_try > self.clock().timestamp():
                continue
            if newest_closed(self.clock()) != target:
                return 0                                              # a newer candle has closed; start over
            if not self._one(b, target, cfg["widths"][b.x.name]):
                return 60                                             # the token needs a person
        left = [b.next_try for b in due if b.done != target or b.width != cfg["widths"][b.x.name]]
        after = (target + 2 * CANDLE + SETTLE).timestamp()
        if not left and self.gap:
            self._fill_gap()
        return max(0.0, min([after] + left) - self.clock().timestamp())

    def _after_close(self, cfg) -> float:
        """Once a day: show the day's boards if the app was opened late, and keep how each alert ended."""
        last = dt.datetime.combine(self.day, LAST_CANDLE, IST)
        try:
            for n in cfg["indices"]:
                b = self.boards[n]
                if (b.done != last or b.width != cfg["widths"][n]) and b.next_try <= self.clock().timestamp():
                    b.next_try = self.clock().timestamp() + 300
                    if b.done and b.done < last:
                        self.missed += (last - b.done) // CANDLE
                        self.log.error("charts", f"{n}: no check for the {b.done + CANDLE:%H:%M} to 15:27 candles")
                    self.check(b, last, cfg["widths"][n], alert=False)
                    b.problem = ""
            if self.gap:
                self._fill_gap()
        except NotReady:
            return 10
        except (AuthError, *NETWORK) as e:
            self.log.warn("charts", f"could not read the finished day ({type(e).__name__}); trying again")
            return 30
        with self.lock:
            open_ones = [a for a in self.alerts.values() if not a.get("final")]
            if not self.gap:
                for a in open_ones:
                    a["final"] = True
                    self._save_alert(a)
        return 30

    def _preview(self, cfg):
        """Before the first check: today's strikes around the last known spot price, to look at only."""
        for n in cfg["indices"]:
            b = self.boards[n]
            expiry, ids = self.dh.options(n, self.day)
            if b.spot is None:
                continue
            step = step_near({k for k, _ in ids}, b.spot, b.x.step)
            atm, strikes = bracket(b.spot, step, cfg["widths"][n])
            with self.lock:
                if (atm, strikes, expiry) != (b.atm, b.strikes, b.expiry):
                    b.atm, b.step, b.strikes, b.expiry = atm, step, strikes, expiry
                    b.charts = {(k, t): Chart(ids[(k, t)]) for k in strikes for t in ("CE", "PE") if (k, t) in ids}

    def _one(self, b: Board, target, width) -> bool:
        """Check one index. A failure stays with this index; only a token problem (False) stops the round."""
        name = b.x.name
        self.idle.clear()
        try:
            late = b.done and b.done.date() == target.date() and target - b.done > CANDLE
            if late:
                self.missed += (target - b.done) // CANDLE - 1
                self.log.error("charts", f"{name}: no check for the {b.done + CANDLE:%H:%M} to "
                                      f"{target - CANDLE:%H:%M} candles")
            self.check(b, target, width)
            self.told, b.problem, b.next_try = False, "", 0.0
        except NotReady as e:
            b.next_try = self.clock().timestamp() + 10
            b.problem = str(e)
        except AuthError as e:
            if not self.told:
                self.told = True
                self.log.error("charts", str(e))
                self.tg.post("ALERTS PAUSED\n\nThe Dhan access token has expired or was refused. "
                             "Save a new one in the app to resume.")
            b.problem = str(e)
            return False
        except NETWORK as e:
            b.next_try = self.clock().timestamp() + 20
            b.problem = str(e) if isinstance(e, DataError) else f"network problem ({type(e).__name__})"
            self.log.warn("charts", f"{name} {target:%H:%M}: {b.problem}; trying again in 20 s")
        finally:
            self.idle.set()
        return True

    def check(self, b: Board, target: dt.datetime, width: int, alert: bool = True):
        x, day, began = b.x, target.date(), time.monotonic()
        back = day - dt.timedelta(days=WARMUP_DAYS)
        all_spot = candles(minutes(self.dh.bars(x.spot_id, "IDX_I", "INDEX", back, day)))
        today = [r for r in all_spot if r[0].date() == day]
        spot = [r for r in today if r[0] <= target]
        whole = spot and spot[-1][0] == target and spot[-1][6] >= target + dt.timedelta(minutes=2)
        if not whole:
            if self.clock() - target - CANDLE < dt.timedelta(seconds=90) and not b.empty:
                raise NotReady(f"the {target:%H:%M} candle is not complete at Dhan yet")
            if not spot or spot[-1][0] < target:
                with self.lock:
                    b.empty, b.done, b.width = not today, target, width
                self.log.warn("charts", f"{x.name}: Dhan has no {target:%H:%M} candle"
                                        f"{' (a holiday?)' if b.empty else ''}; skipped")
                return
        expiry, ids = self.dh.options(x.name, day)
        close = float(spot[-1][4])
        step = step_near({k for k, _ in ids}, close, x.step)
        atm, strikes = bracket(close, step, width)
        rows, mins, missing = {}, {}, []
        for strike in strikes:
            for typ in ("CE", "PE"):
                k, sid = (strike, typ), ids.get((strike, typ))
                if sid is None:
                    missing.append(f"{strike} {typ}")
                    self.log.warn("charts", f"{x.name} {strike} {typ} is not in the contract list")
                    continue
                try:
                    mins[sid] = minutes(self.dh.bars(sid, x.seg, "OPTIDX", back, day))
                except DataError as e:
                    missing.append(f"{strike} {typ}")
                    self.log.error("charts", f"{x.name} {strike} {typ} {target:%H:%M} not checked: {e}")
                    continue
                rows[k] = compute(candles(mins[sid]), day)
                if not any(r["t"] == target for r in rows[k]):
                    missing.append(f"{strike} {typ}")
        found = matches(target, rows, strikes)
        with self.lock:
            old = b.charts
            b.charts = {}
            for k, r in rows.items():
                c = old.get(k)
                b.charts[k] = c if c and c.sid == ids[k] else Chart(ids[k])
                b.charts[k].set(r, target)
            b.spark = [(r[0], float(r[4])) for r in spot]
            b.spot = b.spot if b.spot and self._price_fresh() else close
            b.atm, b.step, b.strikes, b.expiry, b.empty = atm, step, strikes, expiry, False
            b.sigs = {k: self._hit(b, k, a, ids[k]) for hits in found.values() for k, a in hits}
            b.done, b.width = target, width
            for sid, m in mins.items():
                self._absorb(sid, m)
            for side, hits in found.items():
                if hits and alert:
                    self._alert(b, target, side, hits, close, ids)
            took = round(time.monotonic() - began, 1)
            self.times[f"{target:%H:%M}"] = round(self.times.get(f"{target:%H:%M}", 0) + took, 1)
            b.last = {"at": self.clock().isoformat(timespec="seconds"), "candle": f"{target:%H:%M}",
                      "seconds": took, "charts": len(rows),
                      "expected": 2 * len(strikes), "missing": missing}
        self.log.info("charts", f"{x.name} {target:%H:%M} spot {close:.2f} ATM {atm}: {len(found['CE'])} CE / "
                                f"{len(found['PE'])} PE match" + (f"; no candle for {', '.join(missing)}" if missing else ""))
        before = next((r[0].date() for r in reversed(all_spot) if r[0].date() < day), None)
        if b.prev_close is None and before:                           # last, so it never holds up an alert
            try:
                b.prev_close = self.dh.official_close(x.spot_id, before)
            except NETWORK as e:
                self.log.info("charts", f"{x.name}: yesterday's close not read yet ({type(e).__name__})")

    # ------------------------------------------------------------ alerts
    def _hit(self, b: Board, k: tuple, a: dict, sid: int) -> dict:
        r = a["row"]
        return {"strike": k[0], "typ": k[1], "sid": sid, "label": label(k[0], k[1], b.atm, b.step),
                "cross": a["cross"], "break": a["break"], "st": a["st_ok"], "met": met(a),
                "late": a.get("after", 0), "price": num(r["close"]), "smma": num(r["smma"]), "vwap": num(r["vwap"])}

    def _alert(self, b: Board, target, side, hits, spot, ids):
        key = f"{target:%Y-%m-%d %H:%M}|{b.x.name}|{side}"
        if key in self.alerts:
            return
        a = {"key": key, "index": b.x.name, "candle": f"{target:%H:%M}", "side": side, "expiry": b.expiry,
             "spot": num(spot), "atm": b.atm, "at": self.clock().isoformat(timespec="seconds"), "sent": None,
             "hits": [self._hit(b, k, h, ids[k]) for k, h in hits],
             "text": text(b.x.name, target, side, hits, b.expiry, spot, b.atm, b.step)}
        self._watch(a)
        self.alerts[key] = a
        self._save_alert(a)

        def then(ok):
            with self.lock:
                a["sent"] = ok
                self._save_alert(a)
        self.tg.post(a["text"], then)

    def _save_alert(self, a: dict):
        """Written before sending and again with the result; the newest line for a key counts."""
        moving = () if a.get("final") else ("now", "high", "low")
        keep = {**a, "hits": [{k: v for k, v in h.items() if k not in moving} for h in a["hits"]]}
        try:
            with (self.data / "alerts.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(keep) + "\n")
        except OSError as e:
            self.log.error("app", f"the alert could not be saved ({type(e).__name__})")

    def _load_alerts(self, day: dt.date) -> dict:
        out = {}
        for a in self.history(str(day)):
            if not a.get("final"):
                self._watch(a)
            out[a["key"]] = a
        return out

    def days(self) -> list[str]:
        """Days that have saved alerts, newest first."""
        path = self.data / "alerts.jsonl"
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
        return sorted({x[9:19] for x in lines if x.startswith('{"key": "2')}, reverse=True)

    def history(self, day: str) -> list[dict]:
        """Every alert of one day, oldest first."""
        path, out = self.data / "alerts.jsonl", {}
        if path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith(f'{{"key": "{day}'):
                    try:
                        a = json.loads(line)
                        out[a["key"]] = a
                    except (ValueError, KeyError):
                        continue
        return list(out.values())

    # ------------------------------------------------------------ since the alert
    @staticmethod
    def _watch(a: dict):
        for h in a["hits"]:
            h.update(now=h["price"], high=h["price"], low=h["price"])

    def _hits(self):
        """(epoch when the alert's candle closed, hit) for every strike alerted today."""
        for a in self.alerts.values():
            if a.get("final"):
                continue
            t = dt.datetime.combine(self.day, dt.time.fromisoformat(a["candle"]), IST) + CANDLE
            for h in a["hits"]:
                yield t.timestamp(), h

    def _absorb(self, sid: int, mins: dict):
        """Take highs and lows after the alert from 1-minute bars."""
        for since, h in self._hits():
            if h["sid"] != sid:
                continue
            after = [mins[t] for t in sorted(mins) if t >= since]
            if after:
                h["high"] = num(max([h["high"]] + [m[1] for m in after]))
                h["low"] = num(min([h["low"]] + [m[2] for m in after]))
                if not self._price_fresh():
                    h["now"] = num(after[-1][3])

    def _fill_gap(self):
        """After a restart or a pause: read once what happened to alerted strikes that left the board."""
        with self.lock:
            on_board = {c.sid for b in self.boards.values() for c in b.charts.values()}
            todo = {h["sid"]: INDICES[a["index"]].seg for a in self.alerts.values() for h in a["hits"]
                    if h["sid"] not in on_board}
        try:
            for sid, seg in todo.items():
                m = minutes(self.dh.bars(sid, seg, "OPTIDX", self.day, self.day))
                with self.lock:
                    self._absorb(sid, m)
            self.gap = False
        except (AuthError, *NETWORK) as e:
            self.log.warn("charts", f"could not refresh older alerts ({type(e).__name__}); trying again next candle")

    # ------------------------------------------------------------ live prices
    def session(self) -> bool:
        now = self.clock()
        return now.weekday() < 5 and OPEN <= now.time() < CLOSE and not self._holiday()

    def _holiday(self) -> bool:
        seen = [b for b in self.boards.values() if b.done]
        return bool(seen) and all(b.empty for b in seen)

    def _price_fresh(self) -> bool:
        return self.price_at is not None and (self.clock() - self.price_at).total_seconds() < 15

    def _price_loop(self):
        while True:
            wait = 5.0
            try:
                if self.running and self.ready():
                    wait = self.poll()
            except Exception as e:                                    # noqa: BLE001 - keep the page alive
                self.log.error("prices", f"unexpected {type(e).__name__}: {e}")
            if wait:
                self.sleep(wait)

    def poll(self) -> float:
        """One price request for everything on the page; returns how long to wait before the next."""
        cfg = self.settings()
        with self.lock:
            ids: dict = {"IDX_I": [], "NSE_FNO": set(), "BSE_FNO": set()}
            for n in cfg["indices"]:
                b = self.boards[n]
                ids["IDX_I"].append(b.x.spot_id)
                ids[b.x.seg] |= {c.sid for c in b.charts.values()}
            for a in self.alerts.values():
                ids[INDICES[a["index"]].seg] |= {h["sid"] for h in a["hits"]}
        began = time.monotonic()
        try:
            got = self.dh.quotes({k: sorted(v) for k, v in ids.items()})
        except AuthError as e:
            self._price_failed(str(e))
            return 10
        except NETWORK as e:
            self._price_failed(str(e) if isinstance(e, DataError) else type(e).__name__)
            return min(10, self.price_fails)
        now = self.clock()
        if self.price_fails >= 5:
            self.log.info("prices", "live prices are back")
        self.price_fails = 0
        open_now = self.session()
        with self.lock:
            if self.price_at and (now - self.price_at).total_seconds() > 60 and open_now:
                self.gap = True
            self.price_at, self.price_ms = now, round(1000 * (time.monotonic() - began))
            for b in self.boards.values():
                if b.x.spot_id in got:
                    b.spot = got[b.x.spot_id]["price"]
                for c in b.charts.values():
                    if c.sid in got:
                        if open_now:
                            c.tick(now, got[c.sid]["price"], got[c.sid]["volume"])
                        else:
                            c.price = got[c.sid]["price"]
            if open_now:
                for _, h in self._hits():
                    if h["sid"] in got:
                        p = num(got[h["sid"]]["price"])
                        h.update(now=p, high=max(h["high"], p), low=min(h["low"], p))
            waiting = any(not self.boards[n].charts for n in cfg["indices"])
        if open_now:
            return 0                                                  # the pace itself keeps 1.1 s
        if waiting:
            return 5                                                  # the strikes are not known yet
        return 5 if now.weekday() < 5 and dt.time(9, 0) <= now.time() < OPEN else 60

    def _price_failed(self, why: str):
        self.price_fails += 1
        if self.price_fails == 5:                                     # one or two are normal
            self.log.warn("prices", f"live prices stopped: {why}. Alerts are not affected")

    def _heartbeat(self):
        last = self.clock()
        while True:
            self.sleep(5)
            now = self.clock()
            self.beat(last, now)
            last = now
            if self.awake.set(self.needed(now)):
                self.log.info("app", "keeping the computer awake" if self.awake.on else "the computer may sleep again")

    def needed(self, now) -> bool:
        """Is this a time when a sleeping computer would miss something?"""
        return self.running and now.weekday() < 5 and dt.time(9, 0) <= now.time() < dt.time(15, 35)

    def beat(self, last, now):
        if (now - last).total_seconds() > 60:
            words = f"the computer was asleep from {last:%H:%M} to {now:%H:%M}"
            opens, closes = (dt.datetime.combine(now.date(), t, IST) for t in (OPEN, CLOSE))
            if now.weekday() >= 5 or now <= opens or last >= closes:      # nothing was missed, so no warning
                self.log.info("app", words)
                self.wake.set()
                return
            with self.lock:
                self.gaps.append({"from": last.isoformat(timespec="seconds"), "to": now.isoformat(timespec="seconds")})
                self.gap = True
            self.log.warn("app", words)
            self.wake.set()

    # ------------------------------------------------------------ replay
    def replay(self, day: dt.date, names, width: int | None = None, progress=lambda done, total: None,
               stop=lambda: False) -> dict:
        """What would have been sent on `day`. Never sends. Gives way to the live check."""
        widths = self.settings()["widths"] if width is None else dict.fromkeys(INDICES, width)
        today = self.clock().date()
        to, back = min(day + dt.timedelta(days=1), today), day - dt.timedelta(days=WARMUP_DAYS)
        limit = newest_closed(self.clock()) if day == today else dt.datetime.combine(day, LAST_CANDLE, IST)
        plans, notes, alerts, done = [], [], [], 0
        first = self.dh.contracts()["first"]
        if str(day) < first:
            notes.append(f"The saved contract list starts on {first}. If an expiry fell between {day} and then, "
                         "a later expiry is used here.")

        def bars(*a):
            self.idle.wait(60)
            return minutes(self.dh.bars(*a), day)

        for n in names:
            x = INDICES[n]
            spot = [r for r in candles(bars(x.spot_id, "IDX_I", "INDEX", day, to)) if limit and r[0] <= limit]
            if not spot:
                notes.append(f"Dhan has no {n} candles for {day}.")
                continue
            expiry, ids = self.dh.options(n, day)
            step = step_near({k for k, _ in ids}, float(spot[0][4]), x.step)
            need = sorted({k for r in spot for k in bracket(r[4], step, widths[n])[1]})
            plans.append((x, spot, expiry, ids, step, [(k, t) for k in need for t in ("CE", "PE") if (k, t) in ids]))
        total = sum(len(p[5]) for p in plans)
        for x, spot, expiry, ids, step, need in plans:
            charts = {}
            for k in need:
                if stop():
                    return {"day": str(day), "alerts": [], "notes": ["Stopped."], "charts": done}
                charts[k] = compute(candles(bars(ids[k], x.seg, "OPTIDX", back, to)), day)
                done += 1
                progress(done, total)
            found: dict = {}
            for k, rows in charts.items():                            # each chart's events once, then the bracket
                for a in events(rows):
                    found.setdefault((a["row"]["t"], k[1]), []).append((k, a))
            for r in spot:
                atm, strikes = bracket(r[4], step, widths[x.name])
                for side in ("CE", "PE"):
                    hits = [h for h in sorted(found.get((r[0], side), []), key=lambda h: h[0]) if h[0][0] in strikes]
                    if hits:
                        view = Board(x)
                        view.atm, view.step = atm, step
                        shown = [self._hit(view, k, a, ids[k]) for k, a in hits]
                        for h, (k, _) in zip(shown, hits):             # how it went on until the close
                            after = [c for c in charts[k] if c["t"] > r[0]]
                            h.update(now=num(after[-1]["close"]) if after else h["price"],
                                     high=num(max([h["price"]] + [c["high"] for c in after])),
                                     low=num(min([h["price"]] + [c["low"] for c in after])))
                        alerts.append({"key": f"{r[0]:%Y-%m-%d %H:%M}|{x.name}|{side}", "index": x.name,
                                       "candle": f"{r[0]:%H:%M}", "side": side, "expiry": expiry, "spot": num(r[4]),
                                       "atm": atm, "hits": shown,
                                       "text": text(x.name, r[0], side, hits, expiry, r[4], atm, step)})
        alerts.sort(key=lambda a: a["key"])
        return {"day": str(day), "alerts": alerts, "notes": notes, "charts": done}

    # ------------------------------------------------------------ what the page reads
    def phase(self) -> str:
        now = self.clock()
        if not self.ready():
            return "setup"
        if not self.running:
            return "stopped"
        if self.dh.token()["state"] != "ok":
            return "token"
        if now.weekday() >= 5 or now.time() >= CLOSE:
            return "closed"
        if self._holiday():
            return "holiday"
        return "before" if now < dt.datetime.combine(now.date(), OPEN, IST) + CANDLE + SETTLE else "watching"

    def state(self) -> dict:
        """Everything the Live page needs. Holds no token, bot or group id."""
        now, cfg = self.clock(), self.settings()
        with self.lock:
            boards = []
            for n in cfg["indices"]:
                b = self.boards[n]
                cells = []
                for (strike, typ), c in b.charts.items():
                    s = c.series()
                    r = s[-1] if s else {}
                    cells.append({"strike": strike, "typ": typ, "price": num(c.price), "smma": num(r.get("smma")),
                                  "vwap": num(r.get("vwap")), "label": label(strike, typ, b.atm, b.step),
                                  "st": c.rows[-1]["st"] == -1 if c.rows else None, "sig": b.sigs.get((strike, typ))})
                expiry, period = self._expiry(n)
                boards.append({"index": n, "spot": num(b.spot), "prev_close": num(b.prev_close), "atm": b.atm,
                               "expiry": b.expiry or expiry, "period": period, "width": cfg["widths"][n], "candle": f"{b.done:%H:%M}" if b.done else None,
                               "strikes": b.strikes, "cells": cells, "problem": b.problem,
                               "spark": [[f"{t:%H:%M}", num(v)] for t, v in b.spark]})
            alerts = [json.loads(json.dumps(a)) for a in self.alerts.values()]
        due = newest_closed(now)
        nxt = (due + 2 * CANDLE if due else dt.datetime.combine(now.date(), OPEN, IST) + CANDLE) + SETTLE
        return {"now": now.isoformat(timespec="seconds"), "phase": self.phase(), "boards": boards, "alerts": alerts,
                "next_check": nxt.isoformat(timespec="seconds"), "price_age": self._price_age(),
                "token": self.dh.token(), "sending": self.sending, "problem": self.config_problem}

    def _expiry(self, n: str) -> tuple:
        """Nearest listed expiry and whether the index has weekly ones; from memory only."""
        listed = sorted(x for x in (self.dh._list or {}).get("options", {}).get(n, {}) if x >= str(self.day))
        if not listed:
            return None, None
        near = len(listed) > 1 and (dt.date.fromisoformat(listed[1]) - dt.date.fromisoformat(listed[0])).days <= 8
        return listed[0], "weekly" if near else "monthly"

    def _price_age(self):
        return round((self.clock() - self.price_at).total_seconds(), 1) if self.price_at else None

    def chart(self, index: str, strike: int, typ: str, expiry: str | None = None) -> dict:
        """Candles for the popup: from the board, or read once per candle for a strike that left it."""
        b, now = self.boards[index], self.clock()
        with self.lock:
            c = b.charts.get((strike, typ)) if expiry in (None, b.expiry) else None
            exp = expiry or b.expiry
        if exp is None:
            raise DataError(f"{index} has not been checked yet")
        if c is None:
            sid = self.dh.contracts()["options"].get(index, {}).get(exp, {}).get(f"{strike}{typ}")
            if sid is None:
                raise DataError(f"{index} {strike} {typ} is not in the contract list")
            k, stamp = (index, strike, typ, exp), newest_closed(now)
            if k not in self.extra or self.extra[k][0] != stamp:
                self.idle.wait(30)
                rows = compute(candles(minutes(self.dh.bars(sid, b.x.seg, "OPTIDX", self.day - dt.timedelta(
                    days=WARMUP_DAYS), self.day))), self.day)
                c = Chart(int(sid))
                if stamp:
                    c.set(rows, stamp)
                self.extra[k] = (stamp, c)
            c = self.extra[k][1]
        with self.lock:
            rows = [{"t": f"{r['t']:%H:%M}", "o": num(r["open"]), "h": num(r["high"]), "l": num(r["low"]),
                     "c": num(r["close"]), "v": int(r["vol"]), "smma": num(r["smma"]), "vwap": num(r["vwap"]),
                     "st": None if r["st"] is None else r["st"] == -1, "live": r.get("live", False)}
                    for r in c.series()]
            marks = sorted({a["candle"] for a in self.alerts.values() for h in a["hits"] if h["sid"] == c.sid})
            on_board = (strike, typ) in b.charts and c is b.charts[strike, typ]
        return {"index": index, "strike": strike, "typ": typ, "expiry": exp, "candles": rows, "alerts": marks,
                "label": label(strike, typ, b.atm, b.step) if b.atm else "", "live": on_board and self.session(),
                "links": links(b.x, strike, typ, exp, c.sid)}

    def health(self) -> dict:
        """Facts recorded while working; asking for them costs no request."""
        now, on = self.clock(), self.settings()["indices"]
        with self.lock:
            idx = [{"index": n, **self.boards[n].last, "problem": self.boards[n].problem, "on": n in on,
                    "alerts": sum(a["index"] == n for a in self.alerts.values())} for n in INDICES]
            times = list(self.times.items())
            sent = [a["sent"] for a in self.alerts.values()]
            listed = (self.dh._list or {}).get("fetched") or None
        return {"phase": self.phase(), "price_age": self._price_age(), "price_ms": self.price_ms, "indices": idx,
                "checks": {"done": len(times), "missed": self.missed, "times": times[-40:]},
                "token": self.dh.token(), "sending": self.sending,
                "telegram": {"sent": sent.count(True), "failed": sent.count(False),
                             "waiting": self.tg.queue.qsize(), "last": self.tg.last},
                "contracts": listed, "errors": self.log.today(), "latest": self.log.newest(),
                "limits": {"charts": {**self.dh.charts.usage(), **LIMITS["charts"]},
                           "prices": {**self.dh.prices.usage(), **LIMITS["prices"]}},
                "sleeps": list(self.gaps), "clock_off": self.dh.clock_off,
                "system": {"version": __version__, "python": platform.python_version(), "os": platform.platform(terse=True),
                           "started": self.started_at.isoformat(timespec="seconds"),
                           "up_seconds": int((now - self.started_at).total_seconds()),
                           "cpu": round(self.process.cpu_percent(), 1), "log_bytes": self.log.size(),
                           "memory_mb": round(self.process.memory_info().rss / 1e6)}}

    def check_everything(self) -> dict:
        """The Health page's button: one price request and one Telegram getMe. Sends nothing, renews nothing."""
        try:
            got = self.dh.quotes({"IDX_I": [x.spot_id for x in INDICES.values()]})
            dhan = {"ok": len(got) == len(INDICES), "why": "" if len(got) == len(INDICES) else "prices are missing"}
        except (AuthError, *NETWORK) as e:
            dhan = {"ok": False, "why": str(e) if isinstance(e, (AuthError, DataError)) else type(e).__name__}
        ok, why = self.tg.check()
        return {"dhan": dhan, "telegram": {"ok": ok, "why": why}}
