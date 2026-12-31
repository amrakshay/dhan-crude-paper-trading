"""The web side: what it allows, what it refuses, and that no token ever comes back."""
import json
import re
import time

import pytest
from test_engine import DAY, INDICES, at, jwt, make                                   # noqa: F401

from option_alerts.dhan import QUOTE_URL, Dhan
from option_alerts.server import create_app
from option_alerts.telegram import Telegram

PORT = 8421
BOT = "1234567890:AAbbCCddEEffGGhhIIjjKKllMMnn"
HERE = f"http://127.0.0.1:{PORT}"


class Site:
    def __init__(self, e):
        self.e = e
        app = create_app(e, PORT)
        self.c, self.app, self.seen = app.test_client(), app, []

    def _keep(self, r):
        self.seen.append(r.get_data(as_text=True) + str(r.headers))
        return r

    def get(self, path, **k): return self._keep(self.c.get(path, base_url=HERE, **k))
    def post(self, path, j=None, **k): return self._keep(self.c.post(path, json=j or {}, base_url=HERE, **k))


@pytest.fixture
def site(make):                                                                       # noqa: F811
    e = make(now=at(11, 0, 30))
    e.dh.try_token = lambda t: "" if "good" in t or t.count(".") == 2 else "Dhan refused this token (401)."
    e.tick(); e.poll()
    return Site(e)


# ------------------------------------------------------------------ who may ask
def test_other_hosts_and_websites_are_refused(site):
    c = site.c
    assert c.get("/api/state", base_url="http://evil.test:8421").status_code == 403
    assert c.get("/api/state", base_url="http://127.0.0.1:9999").status_code == 403
    assert site.get("/api/state", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert site.post("/api/watching", {"on": False}, headers={"Origin": "https://evil.test"}).status_code == 403
    assert site.post("/api/watching", {"on": False}, headers={"Origin": "null"}).status_code == 403
    assert c.post("/api/watching", data='{"on": false}', content_type="text/plain", base_url=HERE).status_code == 415
    assert site.e.running
    assert site.post("/api/watching", {"on": False}, headers={"Origin": HERE}).status_code == 200


def test_every_change_needs_post(site):
    changing = {"/api/watching", "/api/dhan-token", "/api/telegram", "/api/telegram/test", "/api/telegram/groups", "/api/check", "/api/replay/stop"}
    for path in changing:
        assert site.get(path).status_code in (404, 405)


def test_files_outside_the_web_folder_are_not_served(site):
    for p in ("/config.ini", "/../config.ini", "/%2e%2e/config.ini", "/data/alerts.jsonl", "/..%2fapp.py"):
        assert site.get(p).status_code == 404


def test_safe_headers(site):
    h = site.get("/api/ping").headers
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"] and h["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in h


# ------------------------------------------------------------------ secrets
def test_no_answer_or_file_ever_holds_a_token(site, tmp_path):
    e, new = site.e, jwt(at(22, 0).timestamp())
    old = e.cfg.load()
    e.tg.check = lambda bot="": (True, "")
    e.tg.send = lambda m: (False, f"401 {BOT}")
    site.post("/api/dhan-token", {"token": new})
    site.post("/api/telegram", {"bot_token": BOT, "chat_id": "-100555"})
    site.post("/api/telegram/test")
    e.log.error("app", f"boom {new} {BOT} {old['dhan']}")
    e.boards["NIFTY"].problem = f"leaked {new}"                       # the last net must catch even this
    b = e.boards["NIFTY"]
    for p in ("state", "settings", "health", "log", "alerts", "replay", "ping",
              f"chart?index=NIFTY&strike={b.atm}&typ=CE"):
        assert site.get("/api/" + p).status_code == 200
    site.post("/api/check"); site.post("/api/settings", {"auto_renew": False}); site.post("/api/settings", {"x": new})
    everything = "".join(site.seen) + "".join(p.read_text() for p in (tmp_path / "data").iterdir())
    for secret in (new, BOT, BOT.split(":")[1], old["dhan"], old["bot"]):
        assert secret not in everything
    assert "[hidden]" in everything and e.cfg.load()["dhan"] == new and e.cfg.load()["bot"] == BOT
    s = site.get("/api/settings").json
    assert (s["dhan"]["ending"], s["telegram"]["ending"], s["telegram"]["chat_id"]) == (new[-4:], BOT[-4:], "-100555")


def test_a_refused_token_changes_nothing(site):
    before = site.e.cfg.path.read_text()
    r = site.post("/api/dhan-token", {"token": "x" * 40})
    assert r.status_code == 400 and "refused" in r.json["error"]
    for bad in ("", "short", "a b" * 20, "line\nbreak" * 5):
        assert site.post("/api/dhan-token", {"token": bad}).status_code == 400
    assert site.e.cfg.path.read_text() == before


def test_token_check_explains_itself(tmp_path):
    from test_engine import Clock, Reply
    from option_alerts.config import Config
    from option_alerts.journal import Journal
    clock = Clock(at(11, 0))
    d = Dhan(Config(tmp_path / "config.ini"), Journal(None, clock), tmp_path, clock, lambda s: None)
    good, asked = jwt(at(22, 0).timestamp()), []
    answer = [Reply(200, {"data": {"IDX_I": {}}, "status": "success"})]
    d.http_prices.post = lambda url, **k: asked.append(url) or answer[0]
    assert d.try_token(good) == "" and asked == [QUOTE_URL]
    assert "does not look like" in d.try_token("abc") and "expired" in d.try_token(jwt(at(9, 0).timestamp()))
    answer[0] = Reply(401, {"errorMessage": f"bad {good}"})
    assert "refused" in d.try_token(good) and good not in d.try_token(good)
    answer[0] = Reply(503)
    assert "busy" in d.try_token(good)


# ------------------------------------------------------------------ settings
def test_settings(site):
    r = site.post("/api/settings", {"indices": ["SENSEX", "NIFTY"], "strikes": {"SENSEX": 5}, "auto_renew": False}).json
    assert [(i["index"], i["on"], i["strikes"]) for i in r["indices"]] == [
        ("NIFTY", True, 3), ("BANKNIFTY", False, 3), ("SENSEX", True, 5)] and r["dhan"]["auto_renew"] is False
    site.e.tick()
    assert [len(b["cells"]) for b in site.get("/api/state").json["boards"]] == [14, 22]
    for bad in ({"indices": []}, {"indices": ["BANKEX"]}, {"strikes": {"NIFTY": 6}}, {"strikes": {"NIFTY": True}},
                {"strikes": {"X": 1}}, {"indices": "NIFTY"}, {"nope": 1}):
        assert site.post("/api/settings", bad).status_code == 400, bad


def test_telegram_settings(site):
    site.e.tg.check = lambda bot="": (False, "401 Unauthorized")
    assert "does not know" in site.post("/api/telegram", {"bot_token": BOT}).json["error"]
    assert site.post("/api/telegram", {"chat_id": "-100123456"}).status_code == 200
    for bad in ({"chat_id": "hello there"}, {"chat_id": "-1\n[dhan]"}, {"bot_token": "nope"}, {}):
        assert site.post("/api/telegram", bad).status_code == 400
    assert site.e.cfg.load()["chat"] == "-100123456"


def test_find_my_group(site):
    t = Telegram(site.e.cfg, site.e.log, lambda s: None)
    site.e.tg.groups = t.groups
    chat = lambda i, name, kind="supergroup": {"id": i, "title": name, "type": kind}         # noqa: E731
    joined = lambda c, s="member": {"my_chat_member": {"chat": c, "new_chat_member": {"status": s}}}  # noqa: E731
    answer = [200, {"ok": True, "result": [
        joined(chat(-1, "Old")), joined(chat(-1, "Old"), "kicked"), {"message": {"chat": chat(9, "", "private")}},
        joined(chat(-2, "Small", "group")), {"message": {"chat": chat(-2, "Small", "group"), "migrate_to_chat_id": -1002}},
        {"message": {"chat": chat(-1002, "Small")}}, {"poll": {}}, joined(chat(-1003, "<b>Alerts</b>", "channel"), "administrator")]}]
    asked = []

    def post(url, **k):
        asked.append(url)
        return type("R", (), {"status_code": answer[0], "json": lambda self: answer[1]})()
    t.http.post = post
    r = site.post("/api/telegram/groups", {"bot_token": BOT})
    assert r.json["groups"] == [{"id": "-1003", "title": "<b>Alerts</b>"}, {"id": "-1002", "title": "Small"}]
    assert asked == [f"https://api.telegram.org/bot{BOT}/getUpdates"]
    assert site.e.cfg.load()["bot"] != BOT                       # looking saves nothing
    answer[:] = [401, {"description": "Unauthorized"}]
    assert "does not know" in site.post("/api/telegram/groups", {"bot_token": BOT}).json["error"]
    assert site.post("/api/telegram/groups", {"bot_token": "nope"}).status_code == 400
    assert not any(BOT in s for s in site.seen)


def test_page_files_have_the_right_type_even_if_the_computer_has_them_wrong(site):
    assert "javascript" in site.get("/app.js").headers["Content-Type"]
    assert "css" in site.get("/style.css").headers["Content-Type"]


# ------------------------------------------------------------------ live
def test_state_and_chart(site):
    s = site.get("/api/state").json
    assert s["phase"] == "watching" and [b["index"] for b in s["boards"]] == list(INDICES)
    c = s["boards"][2]["cells"][0]
    r = site.get(f"/api/chart?index=SENSEX&strike={c['strike']}&typ={c['typ']}").json
    assert r["candles"][-1]["smma"] == c["smma"] and r["links"]["dhan"].startswith("https://charts.dhan.co/?symbol=BSED")
    for q in ("index=X&strike=25000&typ=CE", "index=NIFTY&strike=1&typ=CE", "index=NIFTY&strike=25000&typ=XX", ""):
        assert site.get("/api/chart?" + q).status_code == 400
    assert site.get("/api/chart?index=NIFTY&strike=99999&typ=CE").status_code == 502


def test_stop_and_start(site):
    assert site.post("/api/watching", {"on": False}).json == {"on": False, "phase": "stopped"}
    asked = len(site.e.dh.asked)
    site.e.clock.now = at(11, 10); site.e.tick()
    assert len(site.e.dh.asked) == asked
    assert site.post("/api/watching", {"on": True}).json["phase"] == "watching"
    assert site.post("/api/watching", {}).status_code == 400


def test_alerts_by_day(site):
    e = site.e
    r = site.get("/api/alerts").json
    assert r["day"] == str(DAY) and len(r["alerts"]) == len(e.alerts)
    assert site.get("/api/alerts?day=2026-12-01").json["alerts"] == [] and site.get("/api/alerts?day=x").status_code == 400


def test_replay_runs_in_the_background(site):
    assert site.get("/api/replay").json == {"state": "idle"}
    sent = len(site.e.tg.out)
    assert site.post("/api/replay", {"day": "2026-12-30", "index": "NIFTY"}).status_code == 202
    for _ in range(200):
        j = site.get("/api/replay").json
        if j["state"] != "running":
            break
        time.sleep(.05)
    assert j["state"] == "done" and j["done"] == j["total"] == j["result"]["charts"] and len(site.e.tg.out) == sent
    for bad in ("2027-01-01", "2026-12-27", "x"):
        assert site.post("/api/replay", {"day": bad}).status_code == 400


def test_an_unexpected_error_is_logged_not_shown(site):
    site.e.health = lambda: 1 / 0
    r = site.get("/api/health")
    assert r.status_code == 500 and "ZeroDivision" not in r.get_data(as_text=True)
    assert "ZeroDivisionError" in site.get("/api/log?problems=1").json["entries"][0]["msg"]


def test_health_has_what_the_page_shows(site):
    h = site.get("/api/health").json
    assert h["checks"]["done"] == 1 and h["checks"]["missed"] == 0 and h["indices"][0]["charts"] == 14
    assert {"cpu", "memory_mb", "log_bytes", "version"} <= set(h["system"]) and "latest" in h
    json.dumps(h, allow_nan=False)
    assert not re.search(r"BOTSECRET|signature", json.dumps(h))


def test_the_page_obeys_its_own_security_rules():
    """No inline script or handler (the browser would block it), nothing loaded from the internet."""
    import re
    from pathlib import Path
    web = Path(__file__).resolve().parent.parent / "web"
    page, script, style = (web / n for n in ("index.html", "app.js", "style.css"))
    html = page.read_text()
    assert re.findall(r"<script[^>]*>[^<]*</script>", html) == ['<script src="app.js"></script>']
    for text in (html, script.read_text()):
        assert not re.search(r"""\son[a-z]+\s*=\s*["']""", text)
    assert "http" not in style.read_text().replace("http://www.w3.org/2000/svg", "")
    assert set(re.findall(r"https?://[\w./-]+", html)) <= {"https://github.com/amrakshay", "http://www.w3.org/2000/svg"}
    assert not re.search(r"https?://", script.read_text())
    used = set(re.findall(r'\$\("#([\w]+)"\)', script.read_text()))
    made = set(re.findall(r'id="([\w]+)"', html + script.read_text()))
    assert used <= made, used - made
