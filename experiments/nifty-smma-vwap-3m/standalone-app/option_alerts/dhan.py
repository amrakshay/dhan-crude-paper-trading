"""Everything that talks to Dhan. Four addresses, all read-only, except that RenewToken swaps the token.

There is deliberately no order, funds, holdings or positions address here.
Limits (Dhan v2 documentation, 31 Dec 2026): charts 5 a second and 1,00,000 a day; prices 1 a second.
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import threading
import time
from collections import deque
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

from .config import Config, token_info
from .journal import Journal
from .rule import INDICES, IST

INTRADAY_URL = "https://api.dhan.co/v2/charts/intraday"
DAILY_URL = "https://api.dhan.co/v2/charts/historical"
QUOTE_URL = "https://api.dhan.co/v2/marketfeed/quote"
RENEW_URL = "https://api.dhan.co/v2/RenewToken"
MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
CHART_GAP, QUOTE_GAP = 0.27, 1.1       # 0.27 keeps it to 4 in any second
RENEW_BELOW_H = 20               # so that stopping at 15:30 still leaves enough for the next morning
LIST_READY = dt.time(8, 30)      # a contract list from before this is refreshed once in the morning
LIMITS = {"charts": {"per_second": 5, "per_day": 100_000}, "prices": {"per_second": 1, "per_day": None}}


class AuthError(Exception):
    """The token is missing, expired or refused. Only a person can fix it."""


class DataError(Exception):
    """Dhan answered, but not with data. Worth another try."""


class Pace:
    """At most one request every `gap` seconds, whichever thread asks; counts them too."""

    def __init__(self, gap: float, clock, sleep):
        self.gap, self.clock, self.sleep = gap, clock, sleep
        self.lock = threading.Lock()
        self.next = 0.0
        self.day, self.count, self.refused = clock().date(), 0, 0
        self.stamps: deque = deque(maxlen=50)
        self.peak = 0

    def _roll(self):
        if self.clock().date() != self.day:
            self.day, self.count, self.refused, self.peak = self.clock().date(), 0, 0, 0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            at = max(now, self.next)
            self.next = at + self.gap
        if at > now:
            self.sleep(at - now)
        with self.lock:
            self._roll()
            self.count += 1
            t = time.monotonic()
            self.stamps.append(t)
            self.peak = max(self.peak, sum(1 for s in self.stamps if t - s < 1.0))

    def refuse(self, pause: float):
        """Dhan said 'too many requests': everybody slows down."""
        with self.lock:
            self._roll()
            self.refused += 1
            self.next = max(self.next, time.monotonic() + pause)

    def usage(self) -> dict:
        with self.lock:
            self._roll()
            t = time.monotonic()
            return {"today": self.count, "refused": self.refused, "peak_per_second": self.peak,
                    "last_second": sum(1 for s in self.stamps if t - s < 1.0)}


class Dhan:
    def __init__(self, cfg: Config, log: Journal, data: Path, clock=lambda: dt.datetime.now(IST), sleep=time.sleep):
        self.cfg, self.log, self.data, self.clock, self.sleep = cfg, log, data, clock, sleep
        self.http, self.http_prices = requests.Session(), requests.Session()   # one per thread that hurries
        self.charts, self.prices = Pace(CHART_GAP, clock, sleep), Pace(QUOTE_GAP, clock, sleep)
        self.refused_token = ""          # Dhan rejected this token; do not hammer with it
        self.renew_refused, self.renew_at = "", 0.0
        self.renewed_at = None
        self.clock_off = None            # seconds this computer's clock is ahead of Dhan's
        self._list, self._list_try = None, 0.0
        self.list_lock = threading.Lock()

    # ------------------------------------------------------------ token
    def token(self) -> dict:
        """State of the token for the page. Never the token itself."""
        t = self.cfg.load()["dhan"]
        exp = token_info(t).get("exp")
        now = self.clock().timestamp()
        state = ("missing" if not t else "refused" if t == self.refused_token
                 else "expired" if exp and exp <= now else "ok")
        return {"state": state, "expires": exp, "hours_left": round((exp - now) / 3600, 2) if exp else None,
                "renewed_at": self.renewed_at}

    def _headers(self) -> tuple[str, dict]:
        t = self.cfg.load()["dhan"]
        self.log.hide(t)
        state = self.token()
        if state["state"] == "missing":
            raise AuthError("there is no Dhan access token yet")
        if state["state"] == "expired":
            raise AuthError(f"the Dhan token expired at {dt.datetime.fromtimestamp(state['expires'], IST):%d %b %H:%M}")
        if state["state"] == "refused":
            raise AuthError("Dhan refused this access token")
        return t, {"access-token": t, "client-id": str(token_info(t).get("dhanClientId", "")),
                   "Content-Type": "application/json", "Accept": "application/json"}

    def _post(self, url: str, body: dict, pace: Pace, tries: int, timeout: float) -> dict:
        why = ""
        for attempt in range(tries):
            pace.wait()
            token, headers = self._headers()
            r = (self.http_prices if pace is self.prices else self.http).post(url, json=body, headers=headers, timeout=timeout)
            self._clock(r)
            if r.status_code == 429:
                pace.refuse(2 + 2 * attempt)
                why = "too many requests"
                continue
            head = r.text[:500]
            if r.status_code in (401, 403) or any(x in head for x in ("DH-901", "DH-902", "DH-906")):
                if self.cfg.load()["dhan"] != token:
                    continue                      # it was renewed or replaced while this request was on its way
                if pace is self.charts:           # prices alone being refused must not stop the alerts
                    self.refused_token = token
                raise AuthError(f"Dhan refused the request ({r.status_code}): {head[:200]}")
            if r.status_code == 200:
                try:
                    j = r.json()
                except ValueError:
                    j = None
                if isinstance(j, dict):
                    return j
                why = "an answer that is not data"
            else:
                page = head.lstrip()[:1] == "<"       # a web page made for people, not an answer
                why = f"HTTP {r.status_code}, Dhan's server had a problem" if page else f"HTTP {r.status_code} {head[:150]}"
                if r.status_code < 500:
                    break                         # asking the same thing again will not help
        raise DataError(why or "the token changed during the request")

    def try_token(self, token: str) -> str:
        """Does Dhan accept this token for prices? '' = yes, else why not. The token is not kept."""
        info = token_info(token)
        if not info.get("dhanClientId"):
            return "This does not look like a Dhan access token. Copy the whole text from web.dhan.co."
        if info.get("exp", 0) <= self.clock().timestamp():
            return "This token has already expired. Generate a new one on web.dhan.co."
        self.prices.wait()
        try:
            r = self.http_prices.post(QUOTE_URL, json={"IDX_I": [x.spot_id for x in INDICES.values()]}, timeout=10,
                                      headers={"access-token": token, "client-id": str(info["dhanClientId"]),
                                               "Content-Type": "application/json", "Accept": "application/json"})
            body = r.json()
        except (requests.RequestException, ValueError) as e:
            return f"Dhan could not be reached ({type(e).__name__}). Nothing was saved; try again."
        if r.status_code == 200 and isinstance(body, dict) and body.get("data"):
            return ""
        if r.status_code == 429 or r.status_code >= 500:
            return "Dhan is busy. Nothing was saved; try again in a few seconds."
        self.log.hide(token)
        why = body.get("errorMessage") or body.get("data") if isinstance(body, dict) else ""
        return self.log.clean(f"Dhan refused this token ({r.status_code}). {str(why or '')[:200]}").strip()

    def _clock(self, r):
        try:
            there = parsedate_to_datetime(r.headers["Date"]).timestamp()
            self.clock_off = round(self.clock().timestamp() - there, 1)
        except (KeyError, TypeError, ValueError):
            pass

    def renew_if_needed(self) -> str | None:
        """Swap a still-valid token for a fresh 24-hour one. An expired one cannot be renewed.

        Dhan kills the old token the moment it answers, so the new one must never be lost: the file is
        checked to be writable BEFORE the call, and the new token is also kept in memory.
        Returns a sentence only when a person has to act."""
        cfg = self.cfg.load()
        token, now = cfg["dhan"], self.clock().timestamp()
        info = token_info(token)
        left = info.get("exp", 0) - now
        if (not cfg["renew"] or left <= 0 or left > RENEW_BELOW_H * 3600 or token == self.renew_refused
                or token == self.refused_token or now < self.renew_at):
            return None
        until = f"{dt.datetime.fromtimestamp(info['exp'], IST):%a %d %b %H:%M}"
        self.renew_at = now + 900
        try:
            self.cfg.save({("dhan", "access_token"): token})
        except OSError as e:
            self.log.warn("app", f"config.ini cannot be written ({type(e).__name__}), so the token is not renewed; "
                                 f"it is valid until {until}")
            return None
        self.log.hide(token)
        try:
            r = self.http.get(RENEW_URL, timeout=30, headers={
                "access-token": token, "dhanClientId": str(info.get("dhanClientId", "")), "Accept": "application/json"})
            body = r.json() if r.status_code == 200 else {}
        except (requests.RequestException, ValueError) as e:
            self.log.warn("app", f"token renewal failed ({type(e).__name__}); trying again in 15 minutes")
            return None
        if r.status_code == 429 or r.status_code >= 500:
            self.log.warn("app", f"token renewal failed (HTTP {r.status_code}); trying again in 15 minutes")
            return None
        fresh = (body.get("token") or body.get("accessToken")) if isinstance(body, dict) else None
        if not fresh:
            self.renew_refused = token            # another try will not help; a person must paste a new one
            why = r.text[:200] if r.status_code != 200 else "the answer held no token"
            self.log.error("app", f"Dhan refused to renew the token ({r.status_code}): {why}")
            return f"DHAN TOKEN NOT RENEWED\n\nSave a new access token in the app before {until}, or the alerts will stop."
        self.log.hide(fresh)
        self.cfg.renewed[token] = fresh
        for old in self.cfg.renewed:
            self.cfg.renewed[old] = fresh
        self.renew_at, self.renewed_at = 0.0, self.clock().isoformat(timespec="seconds")
        try:
            self.cfg.save({("dhan", "access_token"): fresh})
        except OSError as e:
            self.log.error("app", f"the renewed token could not be saved ({type(e).__name__}); it works until "
                                  "the app stops, then a new one is needed")
        self.log.info("app", "Dhan token renewed for another 24 hours")
        return None

    # ------------------------------------------------------------ data
    def bars(self, sid, seg: str, inst: str, frm: dt.date, to: dt.date) -> dict:
        """1-minute bars. Ask with to = the day AFTER for a past day: just after midnight Dhan returns
        nothing for yesterday unless the range reaches today (seen 31 Dec 2026)."""
        return self._post(INTRADAY_URL, {"securityId": str(sid), "exchangeSegment": seg, "instrument": inst,
                                         "interval": "1", "fromDate": f"{frm} 09:00:00", "toDate": f"{to} 15:30:00"},
                          self.charts, tries=4, timeout=20)

    def official_close(self, spot_id: int, day: dt.date) -> float | None:
        """The exchange's own close of `day`: an average of the last 30 minutes, not the last price.
        On 30 Dec 2026 the two were 70 points apart for NIFTY. None while Dhan does not have it yet."""
        j = self._post(DAILY_URL, {"securityId": str(spot_id), "exchangeSegment": "IDX_I", "instrument": "INDEX",
                                   "fromDate": str(day), "toDate": str(day + dt.timedelta(days=1))},
                       self.charts, tries=2, timeout=10)
        for t, c in zip(j.get("timestamp") or [], j.get("close") or []):
            if c and dt.datetime.fromtimestamp(int(t), IST).date() == day:
                return float(c)
        return None

    def quotes(self, ids: dict[str, list[int]]) -> dict[int, dict]:
        """{security id: {"price", "volume"}} for everything asked, in one request."""
        j = self._post(QUOTE_URL, {k: v for k, v in ids.items() if v}, self.prices, tries=1, timeout=5)
        out = {}
        for seg in (j.get("data") or {}).values():
            for sid, q in (seg or {}).items():
                if q.get("last_price"):
                    out[int(sid)] = {"price": float(q["last_price"]), "volume": float(q.get("volume") or 0)}
        return out

    # ------------------------------------------------------------ contract list
    def contracts(self) -> dict:
        """{"first", "fetched", "options": {index: {expiry: {"26000CE": security id}}}}

        Dhan drops a contract once it expires, so each list is merged into the saved one.
        That keeps a replay of a past day right."""
        with self.list_lock:
            path, now = self.data / "contracts.json", self.clock()
            if self._list is None:
                try:
                    self._list = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    self._list = {"first": str(now.date()), "fetched": "", "options": {}}
            saved = self._list
            fetched = saved["fetched"]
            ready = str(dt.datetime.combine(now.date(), LIST_READY))
            if fetched[:10] == str(now.date()) and (now.time() < LIST_READY or fetched >= ready):
                return saved
            usable = all(any(x >= str(now.date()) for x in saved["options"].get(n, {})) for n in INDICES)
            if usable and time.monotonic() < self._list_try:
                return saved
            self._list_try = time.monotonic() + 600
            self.log.info("app", "downloading today's contract list from Dhan (about 30 MB, once a day)")
            try:
                r = self.http.get(MASTER_URL, timeout=120)
                r.raise_for_status()
                new = read_master(r.text)
            except (requests.RequestException, KeyError, ValueError) as e:
                if not usable:
                    raise DataError(f"contract list download failed ({type(e).__name__})") from None
                self.log.warn("app", f"contract list download failed ({type(e).__name__}); using the saved one")
                return saved
            for n, expiries in new.items():
                saved["options"].setdefault(n, {}).update(expiries)
            saved["fetched"] = str(now.replace(tzinfo=None, microsecond=0))
            tmp = path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(saved), encoding="utf-8")
                tmp.replace(path)
            except OSError as e:                      # the list in memory is good; only the copy on disk is old
                self.log.warn("app", f"the contract list could not be saved ({type(e).__name__})")
            return saved

    def options(self, index: str, day: dt.date) -> tuple[str, dict]:
        """Nearest expiry on or after `day`, and {(strike, 'CE'|'PE'): security id}."""
        saved = self.contracts()
        listed = saved["options"].get(index, {})
        expiry = min((x for x in listed if x >= str(day)), default=None)
        if expiry is None:
            raise DataError(f"no {index} options in the contract list")
        return expiry, {(int(k[:-2]), k[-2:]): int(sid) for k, sid in listed[expiry].items()}


def read_master(body: str) -> dict:
    new: dict = {n: {} for n in INDICES}
    for row in csv.DictReader(body.splitlines()):
        if row["SEM_INSTRUMENT_NAME"] != "OPTIDX":
            continue
        x = INDICES.get(row["SEM_TRADING_SYMBOL"].split("-")[0])
        if x and row["SEM_EXM_EXCH_ID"] == x.exch:
            k = f"{int(float(row['SEM_STRIKE_PRICE']))}{row['SEM_OPTION_TYPE']}"
            new[x.name].setdefault(row["SEM_EXPIRY_DATE"][:10], {})[k] = int(row["SEM_SMST_SECURITY_ID"])
    empty = [n for n, e in new.items() if not e]
    if empty:
        raise ValueError(f"no options for {', '.join(empty)}")
    return new
