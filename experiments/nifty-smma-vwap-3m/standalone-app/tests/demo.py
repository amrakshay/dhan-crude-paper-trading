"""A made-up market for looking at the page without Dhan or Telegram. Nothing leaves this computer.

  .venv/bin/python tests/demo.py            then open http://127.0.0.1:8499
  POST /demo {"to": "before|watching|token|refused|stopped|closed|holiday|setup|trouble|prices|full", "speed": 6, "unsent": true}
"""
import datetime as dt
import random
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
import requests                                                                       # noqa: E402
from flask import jsonify, request                                                    # noqa: E402
from test_engine import DAY, SPOT, Clock, FakeTelegram, Market, at, jwt               # noqa: E402
from waitress import serve                                                            # noqa: E402

from option_alerts.config import Config                                               # noqa: E402
from option_alerts.dhan import AuthError, DataError, Pace                             # noqa: E402
from option_alerts.engine import Engine                                               # noqa: E402
from option_alerts.rule import INDICES
from option_alerts.server import create_app                                           # noqa: E402

PORT = 8499
SEED = 10                                   # a day with two 3-of-3 signals, at 11:42 and 12:03


class Telegram(FakeTelegram):
    def send(self, msg): return self.ok, "" if self.ok else "400 chat not found"
    def check(self, bot=None): return True, ""
    def groups(self, bot=""): return [{"id": "-1001234567890", "title": "My option alerts"}], ""


class Moving(Market):
    """Options follow the spot, so the boards look like a real market."""

    def official_close(self, spot_id, day):
        return next((SPOT[n] * 1.002 for n in SPOT if INDICES[n].spot_id == spot_id), None)

    def __init__(self, clock):
        super().__init__(clock)
        self.charts, self.prices = Pace(0, clock, lambda s: None), Pace(0, clock, lambda s: None)
        self.list["options"]["BANKNIFTY"] = {"2027-01-25": self.list["options"]["BANKNIFTY"]["2026-12-31"]}
        self.list["options"]["NIFTY"]["2027-01-07"] = self.list["options"]["SENSEX"]["2027-01-07"] = {}
        self.list["fetched"] = "2026-12-30 08:31:02"

    def series(self, sid, day):
        if (sid, day) in self.memo:
            return self.memo[sid, day]
        n, k, t = self.names[sid]
        prem = SPOT[n] * .006
        if k is None:
            g, p, d, out = random.Random(f"demo{SEED}{n}{day}"), float(SPOT[n]), 0.0, []
            for i in range(375):
                o = p
                d = d * .97 + g.gauss(0, 1) * SPOT[n] * .00004
                p += d + g.gauss(0, 1) * SPOT[n] * .0002
                out.append((at(9, 15, day=day).timestamp() + 60 * i, o, max(o, p), min(o, p), p, 0))
        else:
            spot = self.series({v[0]: s for s, v in self.names.items() if v[1] is None}[n], day)
            g, out = random.Random(f"{sid}{day}"), []

            def price(s):
                m = s - k if t == "CE" else k - s
                return round((m + (m * m + 4 * prem * prem) ** .5) / 2, 2)
            for ts, o, h, l, c, _ in spot:                                             # noqa: E741
                a, b = price(o), price(c)
                out.append((ts, a, max(a, b) * (1 + g.random() * .006), min(a, b) * (1 - g.random() * .006), b,
                            g.randint(2000, 90000)))
        self.memo[sid, day] = out
        return out

    def quotes(self, ids):
        out, now = super().quotes(ids), self.clock().timestamp()
        for sid, q in out.items():
            r = next((r for r in self.series(sid, self.clock().date()) if r[0] <= now < r[0] + 60), None)
            if r:
                f = (now - r[0]) / 60
                q["price"] = round((r[1] + (r[4] - r[1]) * f) * (1 + random.gauss(0, .0004 if self.names[sid][1] else 0)), 2)
                q["volume"] -= r[5] * (1 - f)
        return out

    def token(self):
        exp = at(23, 0, day=DAY).timestamp() + 36000
        return {"state": self.token_state, "expires": exp, "renewed_at": None,
                "hours_left": round((exp - self.clock().timestamp()) / 3600, 2)}

    def try_token(self, t): return "" if t.startswith("eyJ") else "Dhan refused this token (401). Invalid token."


def main():
    home = Path(tempfile.mkdtemp(prefix="option-alerts-demo-"))
    clock, cfg = Clock(at(9, 0)), Config(home / "config.ini")
    cfg.load()
    filled = {("dhan", "access_token"): jwt(at(23, 0).timestamp()), ("telegram", "bot_token"): "1234567890:" + "x" * 30,
              ("telegram", "chat_id"): "-1001234567890"}
    cfg.save(filled)
    lock, speed, holiday = threading.RLock(), [1.0], [False]
    e = Engine(home, cfg, clock, lambda s: None, dhan=Moving(clock), telegram=Telegram())
    e.resume()
    quotes = e.dh.quotes

    def ahead(until):
        while clock() < until:
            clock.now += dt.timedelta(seconds=max(1, min(30, e.tick())))
        e.poll()

    def loop():
        last = time.monotonic()
        while True:
            time.sleep(.25)
            now = time.monotonic()
            with lock:
                clock.now += dt.timedelta(seconds=(now - last) * speed[0])
                e.tick()
                for b in e.boards.values():
                    b.empty = b.empty or holiday[0]
                if e.running and e.ready() and (e.session() or e.price_at is None):
                    e.poll()
            last = now
    app = create_app(e, PORT)

    @app.post("/demo")
    def demo():
        j = request.get_json()
        with lock:
            speed[0] = j.get("speed", speed[0])
            to = j.get("to")
            if to:
                e.dh.token_state, e.dh.quotes, e.tg.ok = "ok", quotes, not j.get("unsent")
                holiday[0] = to == "holiday"
                e.dh.fail.clear()
                for b in e.boards.values():
                    b.empty, b.problem = False, ""
                cfg.save(filled)
                if not e.running:
                    e.resume()
            if to == "before":
                clock.now = at(9, 5)
                e._new_day(DAY)
                e.poll()
            elif to in ("watching", "closed"):
                ahead(at(11, 41) if to == "watching" else at(15, 45))
            elif to in ("token", "refused"):
                e.dh.token_state = "expired" if to == "token" else "refused"
                for n in SPOT:
                    e.dh.fail[n] = AuthError("the Dhan token expired at 30 Dec 11:40")
            elif to == "stopped":
                e.pause()
            elif to == "holiday":
                clock.now = at(9, 19)
                e._new_day(DAY)
            elif to == "setup":
                cfg.save({k: "" for k in filled})
            elif to == "trouble":
                e.dh.fail["SENSEX"] = requests.ConnectionError("x")
            elif to == "prices":
                def down(ids): raise DataError("too many requests")
                e.dh.quotes = down
            elif to == "full":
                clock.now = min(clock.now, at(15, 20))
                before = set(e.alerts)
                while clock() < at(15, 25):
                    ahead(clock() + dt.timedelta(seconds=30))
                    if any(h["met"] == 3 for k in set(e.alerts) - before for h in e.alerts[k]["hits"]):
                        break
                    before = set(e.alerts)
        return jsonify(now=str(clock()), phase=e.phase())
    threading.Thread(target=loop, daemon=True).start()
    print(f"demo on http://127.0.0.1:{PORT}, files in {home}", flush=True)
    serve(app, host="127.0.0.1", port=PORT, threads=8, ident=None)


if __name__ == "__main__":
    main()
