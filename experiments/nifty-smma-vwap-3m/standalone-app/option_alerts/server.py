"""The web side: the page and a small JSON API, for this computer only.

Safety: bound to 127.0.0.1; the Host header must be this address (stops DNS tricks); requests started by
other websites are refused; tokens can be saved but never read back; every answer is searched for them.
"""
from __future__ import annotations

import datetime as dt
import mimetypes
import re
import threading
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import HTTPException

from . import __version__
from .config import ConfigError
from .dhan import AuthError, DataError, token_info
from .engine import Engine
from .rule import INDICES

for kind, end in (("text/javascript", ".js"), ("text/css", ".css"), ("image/svg+xml", ".svg")):
    mimetypes.add_type(kind, end)        # some Windows computers have these wrong, and the page would stay blank

WEB = Path(__file__).resolve().parent.parent / "web"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

BOT = re.compile(r"\d{5,20}:[\w-]{20,100}")
NOT_A_BOT = "This does not look like a bot token. It has digits, a colon, then letters."


class Bad(Exception):
    """A problem to show to the user as it is."""

    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


class Replays:
    """One replay at a time, in the background."""

    def __init__(self, e: Engine):
        self.e, self.lock = e, threading.Lock()
        self.job: dict = {"state": "idle"}
        self.cancel = threading.Event()

    def start(self, day: dt.date, names: list[str]):
        with self.lock:
            if self.job["state"] == "running":
                raise Bad("A replay is already running.", 409)
            self.cancel = threading.Event()
            self.job = {"state": "running", "day": str(day), "indices": names, "done": 0, "total": None}
        threading.Thread(target=self._run, args=(self.job, self.cancel, day, names), name="replay", daemon=True).start()

    def _run(self, job, cancel, day, names):
        def progress(done, total):
            job.update(done=done, total=total)
        try:
            job["result"] = self.e.replay(day, names, progress=progress, stop=cancel.is_set)
            job["state"] = "stopped" if cancel.is_set() else "done"
        except (AuthError, DataError) as e:
            job.update(state="failed", error=str(e))
        except requests.RequestException as e:
            job.update(state="failed", error=f"Dhan could not be reached ({type(e).__name__}).")
        except Exception as e:                                        # noqa: BLE001 - tell the page, do not hang
            self.e.log.error("app", f"replay failed: {type(e).__name__}: {e}")
            job.update(state="failed", error="The replay failed. The error log has the details.")


def tail(secret: str) -> str | None:
    return secret[-4:] if len(secret) >= 12 else ("set" if secret else None)


def create_app(e: Engine, port: int) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
    app.json.sort_keys = False
    replays = Replays(e)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    # -------------------------------------------------------- guards
    @app.before_request
    def only_this_page():
        if request.host not in hosts:
            raise Bad("Open this page as http://127.0.0.1:%d" % port, 403)
        origin = request.headers.get("Origin")
        if origin is not None and origin not in {f"http://{h}" for h in hosts}:
            raise Bad("Requests from other websites are refused.", 403)
        if request.path.startswith("/api/") and request.headers.get("Sec-Fetch-Site", "same-origin") not in (
                "same-origin", "none"):
            raise Bad("Requests from other websites are refused.", 403)
        if request.method == "POST" and request.mimetype != "application/json":
            raise Bad("Send JSON.", 415)

    @app.after_request
    def finish(r: Response):
        r.headers.update({"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff",
                          "Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
        if r.is_json:                                                 # the last net; nothing should get this far
            body = r.get_data(as_text=True)
            if any(s in body for s in list(e.log.secrets)):
                r.set_data(e.log.clean(body))
                e.log.error("app", f"a secret was removed from the answer to {request.path}")
        return r

    @app.errorhandler(Exception)
    def failed(x):
        if isinstance(x, Bad):
            return jsonify(error=str(x)), x.code
        if isinstance(x, (AuthError, DataError, ConfigError)):
            return jsonify(error=e.log.clean(str(x))), 502 if not isinstance(x, ConfigError) else 400
        if isinstance(x, requests.RequestException):
            return jsonify(error=f"Dhan could not be reached ({type(x).__name__})."), 502
        if isinstance(x, HTTPException):
            return jsonify(error=x.name), x.code
        e.log.error("app", f"{request.path}: {type(x).__name__}: {x}")
        return jsonify(error="Something went wrong. The error log has the details."), 500

    def body(**kinds) -> dict:
        """The JSON sent, with only the expected fields, each of the expected type."""
        j = request.get_json(silent=True)
        if not isinstance(j, dict):
            raise Bad("Send a JSON object.")
        for k, v in j.items():
            if k not in kinds:
                raise Bad(f"Unknown field: {k[:40]}")
            if not isinstance(v, kinds[k]):
                raise Bad(f"{k} has the wrong type.")
        return j

    def index_of(name) -> str:
        if name not in INDICES:
            raise Bad("Unknown index.")
        return name

    def day_of(s) -> dt.date:
        try:
            return dt.date.fromisoformat(str(s))
        except ValueError:
            raise Bad("Choose a day.") from None

    def save(changes: dict):
        try:
            e.cfg.save(changes)
        except OSError as x:
            raise Bad(f"config.ini could not be saved ({type(x).__name__}).", 500) from None
        e.settings()
        e.wake.set()

    # -------------------------------------------------------- page
    @app.get("/")
    def page():
        if not (WEB / "index.html").exists():
            return Response("Option Alerts is running. The page is built in phase 4.", mimetype="text/plain")
        return send_from_directory(WEB, "index.html")

    @app.get("/<path:name>")
    def files(name):
        return send_from_directory(WEB, name)

    @app.get("/api/ping")
    def ping():
        return jsonify(app="option-alerts", version=__version__)

    # -------------------------------------------------------- live
    @app.get("/api/state")
    def state():
        return jsonify(e.state())

    @app.post("/api/watching")
    def watching():
        on = body(on=bool).get("on")
        if on is None:
            raise Bad("on is missing.")
        if on != e.running:
            e.resume() if on else e.pause()
        return jsonify(on=e.running, phase=e.phase())

    @app.get("/api/chart")
    def chart():
        a = request.args
        if not re.fullmatch(r"\d{3,6}", a.get("strike", "")) or a.get("typ") not in ("CE", "PE"):
            raise Bad("Unknown strike.")
        expiry = str(day_of(a["expiry"])) if a.get("expiry") else None
        return jsonify(e.chart(index_of(a.get("index")), int(a["strike"]), a["typ"], expiry))

    @app.get("/api/alerts")
    def alerts():
        today = str(e.clock().date())
        day = str(day_of(request.args.get("day", today)))
        if day == today:
            with e.lock:
                found = [{**a, "hits": [dict(h) for h in a["hits"]]} for a in e.alerts.values()]
        else:
            found = e.history(day)
        return jsonify(day=day, days=e.days(), alerts=found)

    # -------------------------------------------------------- settings
    @app.get("/api/settings")
    def settings():
        c = e.settings()
        return jsonify(ready=e.ready(), problem=e.config_problem, sending=e.sending,
                       dhan={**e.dh.token(), "ending": tail(c["dhan"]), "auto_renew": c["renew"]},
                       telegram={"ending": tail(c["bot"]), "chat_id": c["chat"]},
                       indices=[{"index": n, "on": n in c["indices"], "strikes": c["widths"][n],
                                 "step": INDICES[n].step} for n in INDICES])

    @app.post("/api/settings")
    def save_settings():
        j = body(indices=list, strikes=dict, auto_renew=bool)
        c, changes = e.settings(), {}
        if "indices" in j:
            names = [index_of(n) for n in j["indices"] if isinstance(n, str)]
            if not names:
                raise Bad("Keep at least one index switched on.")
            changes["alerts", "indices"] = ", ".join(n for n in INDICES if n in names)
        if "strikes" in j:
            for n, v in j["strikes"].items():
                index_of(n)
                if type(v) is not int or not 1 <= v <= 5:
                    raise Bad("Strikes must be between 1 and 5.")
            changes["alerts", "strikes"] = ", ".join(f"{n} {v}" for n, v in {**c["widths"], **j["strikes"]}.items())
        if "auto_renew" in j:
            changes["dhan", "auto_renew"] = "yes" if j["auto_renew"] else "no"
        if changes:
            save(changes)
        return settings()

    @app.post("/api/dhan-token")
    def save_token():
        token = body(token=str).get("token", "").strip().strip("\"'")
        if not re.fullmatch(r"[\w.\-=+/]{20,4000}", token):
            raise Bad("Paste the whole access token.")
        why = e.dh.try_token(token)
        if why:
            raise Bad(why)
        e.log.hide(token)
        save({("dhan", "access_token"): token})
        exp = token_info(token)["exp"]
        e.log.info("app", f"new Dhan token saved, valid until {dt.datetime.fromtimestamp(exp, e.clock().tzinfo):%d %b %H:%M}")
        return settings()

    @app.post("/api/telegram")
    def save_telegram():
        j, changes = body(bot_token=str, chat_id=str), {}
        bot, chat = j.get("bot_token", "").strip(), j.get("chat_id", "").strip()
        if bot:
            if not BOT.fullmatch(bot):
                raise Bad(NOT_A_BOT)
            ok, why = e.tg.check(bot)
            if not ok and why.startswith(("401", "404")):
                raise Bad("Telegram does not know this bot token. Copy it again from @BotFather.")
            if not ok:
                raise Bad(f"The bot token could not be checked: {why}. Nothing was saved.")
            e.log.hide(bot)
            changes["telegram", "bot_token"] = bot
        if chat:
            if not re.fullmatch(r"-?\d{3,20}|@\w{4,40}", chat):
                raise Bad("The group id is a number such as -1001234567890, or @channelname.")
            changes["telegram", "chat_id"] = chat
        if not changes:
            raise Bad("Nothing to save.")
        save(changes)
        e.log.info("app", "Telegram settings saved")
        return settings()

    @app.post("/api/telegram/groups")
    def find_groups():
        bot = body(bot_token=str).get("bot_token", "").strip()
        if bot and not BOT.fullmatch(bot):
            raise Bad(NOT_A_BOT)
        found, why = e.tg.groups(bot)
        if why.startswith(("401", "404")):
            raise Bad("Telegram does not know this bot token. Copy it again from @BotFather.")
        if why:
            raise Bad(f"Telegram could not be asked: {why}.", 502)
        return jsonify(groups=found)

    @app.post("/api/telegram/test")
    def test_message():
        body()
        ok, why = e.tg.send("OPTION ALERTS - TEST MESSAGE\n\nAlerts for "
                            + ", ".join(e.settings()["indices"]) + " will arrive here.\nNot a real signal")
        if not ok:
            raise Bad(f"The test message was not sent: {why}", 502)
        return jsonify(ok=True)

    # -------------------------------------------------------- replay
    @app.post("/api/replay")
    def replay():
        j = body(day=str, index=str)
        day, today = day_of(j.get("day")), e.clock().date()
        if day > today:
            raise Bad("Choose a day that has passed.")
        if day.weekday() >= 5:
            raise Bad("The market is closed on weekends.")
        names = [index_of(j["index"])] if j.get("index") else list(e.settings()["indices"])
        replays.start(day, names)
        return jsonify(replays.job), 202

    @app.get("/api/replay")
    def replay_state():
        return jsonify(dict(replays.job))

    @app.post("/api/replay/stop")
    def replay_stop():
        body()
        replays.cancel.set()
        return jsonify(ok=True)

    # -------------------------------------------------------- health, log
    @app.get("/api/health")
    def health():
        return jsonify(e.health())

    @app.post("/api/check")
    def check():
        body()
        return jsonify(e.check_everything())

    @app.get("/api/log")
    def log():
        return jsonify(entries=e.log.entries(300, problems=request.args.get("problems") == "1"))

    return app
