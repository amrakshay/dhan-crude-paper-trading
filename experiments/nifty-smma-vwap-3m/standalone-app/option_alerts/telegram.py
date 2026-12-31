"""Sends messages to the user's own Telegram group, one after the other, without holding up the checks."""
from __future__ import annotations

import queue
import threading
import time

import requests

from .config import Config, ConfigError
from .journal import Journal

URL = "https://api.telegram.org/bot{token}/{method}"


class Silent:
    """Used with --no-send: everything works, but nothing goes to Telegram."""

    def __init__(self):
        self.queue, self.sent, self.failed, self.last = queue.Queue(), 0, 0, None

    def start(self): pass
    def post(self, msg, then=lambda ok: None): then(None)
    def send(self, msg): return False, "the app was started with --no-send"
    def check(self, bot=""): return False, "the app was started with --no-send"
    def groups(self, bot=""): return [], "the app was started with --no-send"


class Telegram:
    def __init__(self, cfg: Config, log: Journal, sleep=time.sleep):
        self.cfg, self.log, self.sleep = cfg, log, sleep
        self.http = requests.Session()
        self.queue: queue.Queue = queue.Queue()
        self.sent = self.failed = 0
        self.last = None                  # (ok, epoch) of the newest try

    def start(self):
        threading.Thread(target=self._work, name="telegram", daemon=True).start()

    def post(self, msg: str, then=lambda ok: None):
        """Queue a message; `then(ok)` is called once it was sent or given up on."""
        self.queue.put((msg, then))

    def _work(self):
        while True:
            msg, then = self.queue.get()
            try:
                then(self.send(msg)[0])
            except Exception as e:                                    # noqa: BLE001 - the sender must survive
                self.log.error("telegram", f"unexpected {type(e).__name__} while sending")
            finally:
                self.queue.task_done()

    def send(self, msg: str) -> tuple[bool, str]:
        ok, why = self._call("sendMessage", {"text": msg, "disable_web_page_preview": True})
        self.last = (ok, time.time())
        if ok:
            self.sent += 1
        else:
            self.failed += 1
            self.log.error("telegram", f"message not sent: {why}")
        return ok, why

    def check(self, bot: str = "") -> tuple[bool, str]:
        """Is the bot token (the saved one, or `bot`) good? Sends no message."""
        return self._call("getMe", None, tries=1, bot=bot)

    def groups(self, bot: str = "") -> tuple[list[dict], str]:
        """The groups and channels the bot was added to, or saw a message in, during the last 24 hours."""
        try:
            token = bot or self.cfg.load()["bot"]
        except ConfigError as e:
            return [], str(e)
        if not token:
            return [], "the bot token is missing"
        self.log.hide(token)
        try:
            r = self.http.post(URL.format(token=token, method="getUpdates"), json={"timeout": 0}, timeout=20)
            j = r.json()
        except (requests.RequestException, ValueError) as e:
            return [], type(e).__name__                 # never the full error: it holds the bot token
        if r.status_code != 200:
            return [], f"{r.status_code} {j.get('description', '')}"
        found: dict[int, dict] = {}
        for u in j.get("result") or []:
            for kind in ("my_chat_member", "message", "channel_post"):
                m = u.get(kind)
                if not m or m["chat"]["type"] == "private":
                    continue
                c = m["chat"]
                gone = kind == "my_chat_member" and m["new_chat_member"]["status"] in ("left", "kicked")
                found.pop(c["id"], None)                # the newest one ends up last
                if not gone and "migrate_to_chat_id" not in m:      # a group that grew gets a new id
                    found[c["id"]] = {"id": str(c["id"]), "title": str(c.get("title") or "")[:80]}
        return list(found.values())[::-1], ""

    def _call(self, method: str, body: dict | None, tries: int = 3, bot: str = "") -> tuple[bool, str]:
        try:
            cfg = self.cfg.load()
        except ConfigError as e:
            return False, str(e)
        cfg["bot"] = bot or cfg["bot"]
        if not cfg["bot"] or (body is not None and not cfg["chat"]):
            return False, "the bot token or the group id is missing"
        self.log.hide(cfg["bot"])
        if body is not None:
            body = {"chat_id": cfg["chat"], **body}
        why = ""
        for attempt in range(tries):
            try:
                r = self.http.post(URL.format(token=cfg["bot"], method=method), json=body or {}, timeout=20)
                if r.status_code == 200:
                    return True, ""
                j = r.json()
                why = f"{r.status_code} {j.get('description', '')}"
                if r.status_code != 429 and r.status_code < 500:
                    break
                pause = min(60, (j.get("parameters") or {}).get("retry_after", 5))
            except (requests.RequestException, ValueError) as e:
                why, pause = type(e).__name__, 3        # never the full error: it holds the bot token
            if attempt < tries - 1:
                self.log.warn("telegram", f"sending failed ({why}); trying again")
                self.sleep(pause)
        return False, why
