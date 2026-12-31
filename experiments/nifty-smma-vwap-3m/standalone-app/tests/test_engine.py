"""Offline tests: a made-up Dhan and Telegram, and a clock that is moved by hand."""
import base64
import datetime as dt
import json
import math
import random
import re
import sys
from pathlib import Path

import pytest
import requests

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from option_alerts import engine as eng, rule                    # noqa: E402
from option_alerts.config import Config, ConfigError                                  # noqa: E402
from option_alerts.dhan import AuthError, DataError, Dhan, Pace, read_master          # noqa: E402
from option_alerts.journal import Journal                                             # noqa: E402
from option_alerts.live import Chart                                                  # noqa: E402
from option_alerts.rule import IST, INDICES                                           # noqa: E402
from option_alerts.telegram import Telegram                                           # noqa: E402

DAY = dt.date(2026, 12, 30)
SPOT = {"NIFTY": 25100, "BANKNIFTY": 62700, "SENSEX": 81900}


def at(h, m, s=0, day=DAY):
    return dt.datetime.combine(day, dt.time(h, m, s), IST)


def jwt(exp, client="1000000001"):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")   # noqa: E731
    return f"{enc({'typ': 'JWT'})}.{enc({'exp': int(exp), 'dhanClientId': client})}.signature{int(exp)}"


class Clock:
    def __init__(self, now): self.now = now
    def __call__(self): return self.now
    def sleep(self, s): self.now += dt.timedelta(seconds=s)


class FakeTelegram:
    def __init__(self):
        self.out, self.ok, self.sent, self.failed, self.last = [], True, 0, 0, None
        import queue
        self.queue = queue.Queue()
    def start(self): pass
    def post(self, msg, then=lambda ok: None): self.out.append(msg); then(self.ok)
    def check(self): return True, ""


class Market:
    """Random but fixed 1-minute bars for two days; only shows minutes that have passed."""

    def __init__(self, clock, days=(dt.date(2026, 12, 29), DAY)):
        self.clock, self.days, self.asked, self.fail = clock, days, [], {}
        self.closes = {d: 25000.0 for d in days}
        self.names, self.memo = {}, {}
        self.list = {"first": "2026-12-01", "fetched": "", "options": {}}
        sid = 100
        for n, x in INDICES.items():
            self.names[x.spot_id] = (n, None, None)
            o = self.list["options"][n] = {"2026-12-31": {}}
            for k in range(SPOT[n] - 40 * x.step, SPOT[n] + 41 * x.step, x.step):
                for t in ("CE", "PE"):
                    sid += 1
                    o["2026-12-31"][f"{k}{t}"] = sid
                    self.names[sid] = (n, k, t)
        self.charts = self.prices = Pace(0, clock, lambda s: None)
        self.clock_off, self.token_state, self._list = 0, "ok", self.list

    def series(self, sid, day):
        if (sid, day) not in self.memo:
            n, k, t = self.names[sid]
            g, p, out = random.Random(f"{sid if k else n}{day}"), float(SPOT[n]) if k is None else 200.0, []
            for i in range(375):
                o = p
                p = max(5.0, p * (1 + g.gauss(0, 0.0005 if k is None else 0.02)))
                out.append((at(9, 15, day=day).timestamp() + 60 * i, o, max(o, p) * 1.001, min(o, p) * 0.999, p,
                            g.randint(100, 9000)))
            self.memo[sid, day] = out
        return self.memo[sid, day]

    def bars(self, sid, seg, inst, frm, to):
        self.asked.append(int(sid))
        n = self.names[int(sid)][0]
        if n in self.fail:
            raise self.fail[n]
        now, rows = self.clock().timestamp(), []
        for d in self.days:
            if frm <= d <= to:
                rows += [r for r in self.series(int(sid), d) if r[0] + 60 <= now]
        return dict(zip(("timestamp", "open", "high", "low", "close", "volume"), map(list, zip(*rows)))) if rows else {}

    def official_close(self, spot_id, day):
        return self.closes.get(day)

    def quotes(self, ids):
        out, now = {}, self.clock().timestamp()
        for seg in ids.values():
            for sid in seg:
                past = [r for r in self.series(sid, self.clock().date()) if r[0] <= now]
                if past:
                    out[sid] = {"price": past[-1][4], "volume": sum(r[5] for r in past)}
                elif self.clock().date() == DAY:                  # like Dhan before the open: yesterday's last price
                    out[sid] = {"price": self.series(sid, self.days[0])[-1][4], "volume": 0}
        return out

    def contracts(self): return self.list
    options = Dhan.options
    def renew_if_needed(self): return None
    def token(self): return {"state": self.token_state, "expires": None, "hours_left": 10, "renewed_at": None}


@pytest.fixture
def make(tmp_path):
    def build(now=at(9, 0), home=tmp_path, conf={}):
        clock = Clock(now)
        cfg = Config(home / "config.ini")
        cfg.load()
        cfg.save({("dhan", "access_token"): jwt(at(23, 0).timestamp()), ("telegram", "bot_token"): "99:BOTSECRET",
                  ("telegram", "chat_id"): "-100777", **conf})
        e = eng.Engine(home, cfg, clock, clock.sleep, dhan=Market(clock), telegram=FakeTelegram())
        e.resume()
        return e
    return build


def run(e, until):
    while e.clock() < until:
        e.clock.now += dt.timedelta(seconds=max(1, min(30, e.tick())))


# ------------------------------------------------------------------ safety
def test_reaches_only_five_dhan_addresses_and_telegram():
    files = [*(HERE.parent / "option_alerts").glob("*.py"), HERE.parent / "app.py"]
    src = "\n".join(p.read_text() for p in files)
    src = re.sub(r"http://(127\.0\.0\.1|\{h\})", "", src)                                 # the app's own page
    called = {u for u in re.findall(r'^[A-Z_]*URL = "(https?://[^"]+)', src, re.M)}
    assert called == {"https://api.dhan.co/v2/charts/intraday", "https://api.dhan.co/v2/charts/historical",
                      "https://api.dhan.co/v2/marketfeed/quote",
                      "https://api.dhan.co/v2/RenewToken", "https://images.dhan.co/api-data/api-scrip-master.csv",
                      "https://api.telegram.org/bot{token}/{method}"}
    links = {"https://www.tradingview.com/chart/", "https://charts.dhan.co/"}         # opened by the user's browser
    assert {u.split("?")[0] for u in re.findall(r"https?://[^\s\"'{}]+", src)} <= {
        u.split("{")[0] for u in called} | links
    for word in ("/orders", "/funds", "fundlimit", "/holdings", "/positions", "/killswitch", "dhanhq", "place_order"):
        assert word not in src


# ------------------------------------------------------------------ rule
def row(i, o, c, smma, vwap, st):
    return {"t": at(9, 15) + i * rule.CANDLE, "open": o, "high": max(o, c), "low": min(o, c), "close": c,
            "vol": 1, "pv": 1, "vv": 1, "smma": smma, "vwap": vwap, "st": st}


def test_all_three_on_one_candle():
    a, = rule.events([row(0, 9, 9, 10, 11, -1), row(1, 9, 13, 12, 11, -1)])
    assert (a["cross"], a["break"], a["st_ok"], rule.met(a)) == (True, True, True, 3)


def test_downward_cross_is_silent():
    assert rule.events([row(0, 12, 12, 12, 11, -1), row(1, 12, 9, 10, 11, 1)]) == []


def test_supertrend_alone_is_silent():
    assert rule.events([row(0, 12, 12, 12, 11, 1), row(1, 12, 13, 12, 11, -1)]) == []


@pytest.mark.parametrize("wait,expect", [(1, 1), (3, 1), (4, 0)])
def test_catch_up_window(wait, expect):
    rows = [row(0, 9, 9, 10, 11, 1), row(1, 12, 12, 12, 11, 1)]
    rows += [row(1 + n, 12, 12, 12, 11, -1 if n == wait else 1) for n in range(1, wait + 1)]
    late = [a for a in rule.events(rows) if a["kind"] == "catchup"]
    assert len(late) == expect
    assert all((a["after"], rule.met(a)) == (wait, 2) for a in late)


def test_no_volume_gives_no_signal():
    assert rule.events([row(0, 9, 9, 10, math.nan, -1), row(1, 9, 13, 12, 11, -1)]) == []


def test_message_names_the_index_first():
    r = row(1, 9, 13, 12, 11, -1)
    a = rule.events([row(0, 9, 9, 10, 11, -1), r])[0]
    msg = rule.text("SENSEX", r["t"], "PE", [((82100, "PE"), a)], "2026-12-31", 82110.5, 82100, 100)
    assert msg.splitlines()[0] == "SENSEX - BEARISH TRADE"
    assert "CHART - SENSEX 82100 PE (31 Dec expiry, ATM)" in msg and "CONDITIONS MET - 3 of 3" in msg


def test_strikes():
    assert rule.bracket(62734, 100, 2) == (62700, [62500, 62600, 62700, 62800, 62900])
    assert rule.label(62900, "CE", 62700, 100) == "OTM+2" and rule.label(62900, "PE", 62700, 100) == "ITM+2"
    wide = list(range(20000, 24000, 500)) + list(range(24000, 26000, 50)) + list(range(26000, 30000, 500))
    assert rule.step_near(wide, 25000, 999) == 50 and rule.step_near([], 25000, 50) == 50


# ------------------------------------------------------------------ live candle
def test_live_candle_moves_then_gives_way_to_dhan():
    c = Chart(1)
    first = {**row(0, 10, 10, 10, 10, 1), "vol": 100, "pv": 1000, "vv": 100}
    c.set([first], first["t"])
    c.tick(at(9, 18, 5), 12, 130)
    c.tick(at(9, 19), 9, 150)
    c.tick(at(9, 20), 11, 160)
    live = c.series()[-1]
    assert [live[k] for k in ("open", "high", "low", "close", "vol")] == [12, 12, 9, 11, 60]
    assert live["smma"] == pytest.approx((10 * 16 + 11) / 17)
    assert live["vwap"] == pytest.approx((1000 + (12 + 9 + 11) / 3 * 60) / 160)
    second = {**row(1, 12, 11, 10.1, 10.2, 1), "vol": 61, "pv": 1650, "vv": 161}
    c.tick(at(9, 21, 1), 11.5, 165)
    c.set([first, second], second["t"])
    s = c.series()
    assert len(s) == 3 and s[1] is second and s[2]["close"] == 11.5


# ------------------------------------------------------------------ whole days
@pytest.mark.parametrize("names,until", [("NIFTY", at(15, 33)), ("BANKNIFTY", at(15, 33)), ("SENSEX", at(15, 33)),
                                         ("NIFTY, BANKNIFTY, SENSEX", at(10, 45, 30))])
def test_live_and_replay_agree(make, names, until):
    e = make(conf={("alerts", "indices"): names})
    run(e, until)
    live, on = list(e.tg.out), e.cfg.load()["indices"]
    if until > at(15, 30):
        e.clock.now = at(18, 0)
    again = [a["text"] for a in e.replay(DAY, on)["alerts"]]
    assert len(live) > 5 and sorted(live) == sorted(again)
    assert all(e.boards[n].done == eng.newest_closed(e.clock()) for n in on)
    assert e.log.today()["charts"]["errors"] == 0


def test_fifteen_requests_per_index(make):
    e = make(now=at(11, 0, 30))
    e.gap = False
    e.tick()
    assert len(e.dh.asked) == 45


def test_a_failing_index_does_not_stop_the_others(make):
    e = make(now=at(11, 0, 30))
    e.dh.fail["NIFTY"] = requests.ConnectionError("x")
    wait = e.tick()
    assert e.boards["NIFTY"].done is None and e.boards["SENSEX"].done == e.boards["BANKNIFTY"].done == at(10, 57)
    assert 15 < wait <= 20
    e.dh.fail.clear()
    e.clock.now += dt.timedelta(seconds=21)
    e.tick()
    assert e.boards["NIFTY"].done == at(10, 57) and e.log.today()["charts"] == {"errors": 0, "warnings": 1}


def test_restart_does_not_send_again(make):
    e = make()
    run(e, at(10, 30))
    sent, state = list(e.tg.out), e.state()["alerts"]
    assert sent
    f = make(now=e.clock())
    f.tick()
    assert not set(f.tg.out) & set(sent)
    for a, b in zip(state, f.state()["alerts"]):            # and the highs and lows are filled in again
        assert a["key"] == b["key"] and b["sent"] is True
        for h, g in zip(a["hits"], b["hits"]):
            assert g["low"] <= g["price"] <= g["high"] and g["high"] >= h["high"] - 0.01


def test_expired_token_pauses_once_and_resumes(make):
    e = make(now=at(11, 0, 30))
    for n in INDICES:
        e.dh.fail[n] = AuthError("expired")
    run(e, at(11, 5))
    assert len(e.tg.out) == 1 and e.tg.out[0].startswith("ALERTS PAUSED")
    e.dh.fail.clear()
    run(e, at(11, 7))
    assert e.boards["NIFTY"].done == at(11, 3)


def test_missed_candles_are_an_error(make):
    e = make(now=at(11, 0, 30))
    e.tick()
    e.beat(e.clock(), at(11, 20))
    e.clock.now = at(11, 20)
    e.tick()
    assert e.log.today()["charts"]["errors"] == 3 and len(e.gaps) == 1 and e.health()["checks"]["missed"] == 15
    e.pause(); e.clock.now = at(11, 50); e.resume(); e.tick()
    assert e.log.today()["charts"]["errors"] == 3           # stopping on purpose is not an error


def test_holiday_is_quiet(make):
    e = make(now=at(9, 10))
    e.dh.days = (dt.date(2026, 12, 29),)
    run(e, at(10, 0))
    assert e.phase() == "holiday" and e.tg.out == [] and not e.session()


def test_switching_index_and_width(make):
    e = make(now=at(11, 0, 30), conf={("alerts", "indices"): "SENSEX", ("alerts", "strikes"): "1"})
    e.tick()
    s = e.state()
    assert [b["index"] for b in s["boards"]] == ["SENSEX"] and len(s["boards"][0]["cells"]) == 6
    e.cfg.save({("alerts", "indices"): "NIFTY, SENSEX", ("alerts", "strikes"): "NIFTY 5, SENSEX 2"})
    e.tick()
    assert [len(b["cells"]) for b in e.state()["boards"]] == [22, 10]


def test_weekend_reads_no_charts(make):
    e = make(now=at(11, 0, day=dt.date(2026, 12, 26)))
    e.tick()
    assert e.dh.asked == [] and e.phase() == "closed" and e.state()["boards"][0]["expiry"] == "2026-12-31"


def test_opened_in_the_evening_shows_the_day_and_sends_nothing(make):
    e = make(now=at(18, 0))
    e.tick(); e.tick()
    assert len(e.dh.asked) == 45 and e.tg.out == [] and e.alerts == {}
    assert all(len(b["cells"]) == 14 and b["candle"] == "15:27" for b in e.state()["boards"])


def test_how_alerts_ended_is_kept_for_later_days(make):
    e = make(now=at(14, 0))
    run(e, at(15, 34))
    a = e.state()["alerts"]
    assert a and all(x["final"] for x in a)
    later = e.history(str(DAY))
    assert [x["hits"] for x in later] == [x["hits"] for x in a] and all(
        h["low"] <= h["now"] <= h["high"] for x in later for h in x["hits"])
    size = (e.data / "alerts.jsonl").stat().st_size
    run(e, at(15, 40))
    assert (e.data / "alerts.jsonl").stat().st_size == size
    f = make(now=at(16, 0))                                  # and a restart does not lose or change it
    f.tick()
    assert f.state()["alerts"] == a


def test_replay_shows_how_each_alert_went_on(make):
    e = make(now=at(18, 0))
    for a in e.replay(DAY, ["NIFTY"])["alerts"]:
        for h in a["hits"]:
            assert h["low"] <= min(h["price"], h["now"]) and h["high"] >= max(h["price"], h["now"])


def test_prices_move_the_page_and_a_price_failure_does_not_stop_alerts(make):
    e = make(now=at(11, 0, 30))
    e.tick(); e.poll()
    before = e.state()
    e.clock.now += dt.timedelta(minutes=1)
    e.poll()
    after = e.state()
    assert before["boards"][0]["cells"] != after["boards"][0]["cells"] and after["price_age"] == 0
    e.dh.quotes = lambda ids: (_ for _ in ()).throw(DataError("down"))
    for _ in range(9):
        e.poll()
    e.clock.now = at(11, 3, 30)
    e.tick()
    assert e.boards["NIFTY"].done == at(11, 0) and e.log.today()["prices"]["warnings"] == 1


def test_strikes_can_be_seen_before_the_open(make):
    e = make(now=at(8, 40))
    e.boards["NIFTY"].spot = 25110.0
    e.tick()
    b = e.state()["boards"][0]
    assert e.phase() == "before" and b["atm"] == 25100 and len(b["cells"]) == 14


def test_chart_for_board_and_for_a_strike_that_left(make):
    e = make(now=at(11, 0, 30))
    e.tick()
    b, n = e.boards["NIFTY"], len(e.dh.asked)
    c = e.chart("NIFTY", b.atm, "CE")
    assert len(c["candles"]) >= 35 and len(e.dh.asked) == n
    e.chart("NIFTY", b.atm + 500, "PE"); e.chart("NIFTY", b.atm + 500, "PE")
    assert len(e.dh.asked) == n + 1


def test_links_are_the_ones_akshay_confirmed():
    n, s = INDICES["NIFTY"], INDICES["SENSEX"]
    assert eng.links(n, 25350, "CE", "2027-01-05", 44043) == {
        "tradingview": "https://www.tradingview.com/chart/?symbol=NSE%3ANIFTY270105C25350&interval=3",
        "dhan": "https://charts.dhan.co/?symbol=NSED44043:NIFTY%2005%20JAN%2025350%20CALL"}
    assert eng.links(s, 82100, "PE", "2026-12-31", 821865)["dhan"] == \
        "https://charts.dhan.co/?symbol=BSED821865:SENSEX%2031%20DEC%2082100%20PUT"


def test_nothing_secret_in_what_the_page_or_files_get(make, tmp_path):
    e = make(now=at(11, 0, 30))
    c = e.cfg.load()
    e.log.hide(c["dhan"], c["bot"])
    e.tick(); e.poll()
    e.log.error("app", f"boom {c['dhan']} {c['bot']}")
    seen = json.dumps([e.state(), e.health(), e.log.entries(), e.chart("NIFTY", e.boards["NIFTY"].atm, "CE")],
                      allow_nan=False)
    seen += "".join(p.read_text() for p in (tmp_path / "data").iterdir())
    for secret in (c["dhan"], c["bot"], c["chat"]):
        assert secret not in seen


# ------------------------------------------------------------------ Dhan client
class Reply:
    def __init__(self, code=200, body=None):
        self.status_code, self.body, self.headers = code, body or {}, {}
        self.text = json.dumps(self.body)
    def json(self): return self.body


@pytest.fixture
def client(tmp_path):
    clock = Clock(at(11, 0))
    cfg = Config(tmp_path / "config.ini")
    cfg.load()
    cfg.save({("dhan", "access_token"): jwt(at(23, 0).timestamp())})
    return Dhan(cfg, Journal(tmp_path / "log.jsonl", clock), tmp_path, clock, lambda s: None)


def test_pace_keeps_the_gap():
    slept = []
    p = Pace(0.25, Clock(at(11, 0)), slept.append)
    for _ in range(5):
        p.wait()
    assert slept[-1] > 0.9 and p.usage()["today"] == 5


def test_too_many_requests_is_retried_and_counted(client):
    replies = [Reply(429), Reply(429), Reply(200, {"open": []})]
    client.http.post = lambda *a, **k: replies.pop(0)
    assert client.bars(1, "NSE_FNO", "OPTIDX", DAY, DAY) == {"open": []}
    assert client.charts.usage()["refused"] == 2


def test_refused_token_is_not_used_again_until_replaced(client):
    calls = []
    client.http.post = lambda *a, **k: calls.append(1) or Reply(401, {"errorCode": "DH-901"})
    for _ in range(3):
        with pytest.raises(AuthError):
            client.bars(1, "NSE_FNO", "OPTIDX", DAY, DAY)
    assert len(calls) == 1 and client.token()["state"] == "refused"
    client.cfg.save({("dhan", "access_token"): jwt(at(22, 0).timestamp())})
    assert client.token()["state"] == "ok"


def test_renewal_saves_the_new_token(client):
    new = jwt(at(23, 0).timestamp() + 86400)
    client.http.get = lambda *a, **k: Reply(200, {"token": new})
    assert client.renew_if_needed() is None and client.cfg.load()["dhan"] == new
    assert new in client.cfg.path.read_text() and new not in (client.data / "log.jsonl").read_text()


def test_renewed_token_survives_a_file_that_cannot_be_saved(client):
    new, save, n = jwt(at(23, 0).timestamp() + 86400), client.cfg.save, []

    def once(changes):
        n.append(1)
        if len(n) > 1:
            raise OSError("disk full")
        save(changes)
    client.cfg.save = once
    client.http.get = lambda *a, **k: Reply(200, {"token": new})
    client.renew_if_needed()
    assert client.cfg.load()["dhan"] == new and client.log.today()["app"]["errors"] == 1


def test_refused_renewal_asks_for_a_person_once(client):
    client.http.get = lambda *a, **k: Reply(400, {"errorMessage": "no"})
    assert "NOT RENEWED" in client.renew_if_needed()
    client.clock.now += dt.timedelta(hours=1)
    assert client.renew_if_needed() is None


def test_auto_renew_off_never_calls(client):
    client.cfg.save({("dhan", "auto_renew"): "no"})
    client.http.get = lambda *a, **k: pytest.fail("called Dhan")
    assert client.renew_if_needed() is None


def test_contract_list_is_read_per_index():
    head = "SEM_EXM_EXCH_ID,SEM_SMST_SECURITY_ID,SEM_INSTRUMENT_NAME,SEM_TRADING_SYMBOL,SEM_EXPIRY_DATE,SEM_STRIKE_PRICE,SEM_OPTION_TYPE"
    rows = ["NSE,1,OPTIDX,NIFTY-Jan2027-25350-CE,2027-01-05 14:30:00,25350.0,CE",
            "NSE,2,OPTIDX,BANKNIFTY-Jan2027-63000-PE,2027-01-25 14:30:00,63000.0,PE",
            "BSE,3,OPTIDX,SENSEX-Dec2026-82100-PE,2026-12-31 15:30:00,82100.0,PE",
            "BSE,4,OPTIDX,SENSEX50-Dec2026-82100-PE,2026-12-31 15:30:00,82100.0,PE",
            "NSE,5,OPTIDX,FINNIFTY-Jan2027-25350-CE,2027-01-25 14:30:00,25350.0,CE"]
    assert read_master("\n".join([head] + rows)) == {
        "NIFTY": {"2027-01-05": {"25350CE": 1}}, "BANKNIFTY": {"2027-01-25": {"63000PE": 2}},
        "SENSEX": {"2026-12-31": {"82100PE": 3}}}
    with pytest.raises(ValueError):
        read_master("\n".join([head] + rows[:2]))


# ------------------------------------------------------------------ settings, Telegram
def test_a_config_from_the_script_keeps_working(tmp_path):
    p = tmp_path / "config.ini"
    p.write_text("# mine\n[dhan]\naccess_token = abc\nauto_renew = no\n\n[telegram]\nbot_token = 1:x\nchat_id = -5\n")
    c = Config(p)
    assert c.load() == {"dhan": "abc", "renew": False, "bot": "1:x", "chat": "-5",
                        "indices": list(INDICES), "widths": dict.fromkeys(INDICES, 3)}
    c.save({("alerts", "indices"): "NIFTY", ("telegram", "chat_id"): "-6"})
    assert c.load()["indices"] == ["NIFTY"] and c.load()["chat"] == "-6" and p.read_text().startswith("# mine")
    with pytest.raises(ConfigError):
        c.save({("telegram", "chat_id"): "-6\n[dhan]"})


def test_telegram_errors_never_show_the_bot_token(tmp_path):
    cfg = Config(tmp_path / "config.ini")
    cfg.load()
    cfg.save({("telegram", "bot_token"): "99:BOTSECRET", ("telegram", "chat_id"): "-1"})
    log = Journal(tmp_path / "log.jsonl")
    t = Telegram(cfg, log, lambda s: None)

    def boom(url, **k):
        raise requests.ConnectionError(url)
    t.http.post = boom
    assert t.send("hi") == (False, "ConnectionError") and t.failed == 1
    assert "BOTSECRET" not in (tmp_path / "log.jsonl").read_text() and log.today()["telegram"]["errors"] == 1


def test_strikes_and_prices_show_soon_after_an_early_start(make):
    e = make(now=at(8, 0))
    assert e.tick() == 2 and e.poll() == 5                    # no spot yet, so both come back quickly
    assert e.tick() == 30 and e.poll() == 60
    assert all(len(b["cells"]) == 14 and b["candle"] is None and any(c["price"] for c in b["cells"])
               for b in e.state()["boards"])


def test_change_is_measured_from_the_official_close(make):
    """NSE closes at the average of the last 30 minutes, so the last price is the wrong base."""
    e = make(now=at(9, 19))
    e.dh.closes = {}                                          # Dhan can be late with it
    e.tick()
    b = e.state()["boards"][0]
    assert b["candle"] == "09:15" and b["prev_close"] is None
    e.dh.closes = {dt.date(2026, 12, 29): 25078.65}
    run(e, at(9, 22))
    assert e.state()["boards"][0]["prev_close"] == 25078.65


def test_official_close_takes_only_the_day_asked_for(tmp_path):
    d = Dhan.__new__(Dhan)
    d.charts = None
    ts = [int(at(0, 0, day=dt.date(2026, 12, x)).timestamp()) for x in (29, 30)]
    d._post = lambda *a, **k: {"timestamp": ts, "close": [25274.85, 25078.65]}
    assert d.official_close(13, dt.date(2026, 12, 30)) == 25078.65
    assert d.official_close(13, dt.date(2026, 12, 31)) is None


def test_sleeping_counts_only_while_the_market_is_open(make):
    e = make(now=at(8, 0))
    e.beat(at(2, 0), at(8, 0)); e.beat(at(16, 0), at(20, 0))
    assert e.gaps == [] and e.log.today()["app"]["warnings"] == 0
    e.beat(at(9, 0), at(9, 30)); e.beat(at(11, 0), at(11, 5))
    assert len(e.gaps) == 2 and e.log.today()["app"]["warnings"] == 2


def test_stays_awake_only_when_a_sleep_would_miss_something(make):
    e = make(now=at(8, 0))
    assert [e.needed(at(h, m)) for h, m in ((8, 59), (9, 0), (12, 0), (15, 34), (15, 35))] == [False, True, True, True, False]
    assert not e.needed(at(12, 0) + dt.timedelta(days=(5 - at(12, 0).weekday()) % 7))           # Saturday
    e.pause()
    assert not e.needed(at(12, 0))


def test_a_file_held_for_a_moment_is_saved_anyway(tmp_path, monkeypatch):
    from option_alerts import config
    c, real, held = Config(tmp_path / "config.ini"), config.os.replace, [3]
    c.load()

    def replace(a, b):
        if held[0]:
            held[0] -= 1
            raise PermissionError
        real(a, b)
    monkeypatch.setattr(config.os, "replace", replace)
    monkeypatch.setattr(config.time, "sleep", lambda s: None)
    c.save({("dhan", "access_token"): "new"})
    assert c.load()["dhan"] == "new" and not held[0]
