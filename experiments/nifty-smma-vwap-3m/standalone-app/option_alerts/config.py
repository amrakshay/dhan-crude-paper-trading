"""config.ini: the tokens and the few settings. A file made by nifty_option_alerts.py works as it is."""
from __future__ import annotations

import base64
import configparser
import json
import os
import re
import threading
import time
from pathlib import Path

from .rule import INDICES

TEMPLATE = """# Keep this file private: anyone who has these tokens can use them.

[dhan]
# web.dhan.co -> My Profile -> Access DhanHQ APIs -> generate an access token (valid 24 hours)
access_token =
# yes = the app swaps the token for a fresh 24-hour one and saves it above.
# The old token stops working at once, so say no if another program uses the same token.
auto_renew = yes

[telegram]
# from @BotFather
bot_token =
# your group or channel id, for example -1001234567890
chat_id =

[alerts]
indices = NIFTY, BANKNIFTY, SENSEX
# strikes on each side of the nearest one, 1 to 5; one number for all, or one per index:
# strikes = NIFTY 3, BANKNIFTY 2, SENSEX 3
strikes = 3
"""
KEYS = {("dhan", "access_token"), ("dhan", "auto_renew"), ("telegram", "bot_token"), ("telegram", "chat_id"),
        ("alerts", "indices"), ("alerts", "strikes")}


class ConfigError(Exception):
    pass


def token_info(token: str) -> dict:
    """The token's own contents (client id, expiry). Read locally; nothing is sent anywhere."""
    try:
        part = token.split(".")[1]
        info = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return info if isinstance(info, dict) else {}
    except (IndexError, ValueError):
        return {}


class Config:
    """Re-reads the file when it changes, so a token pasted there needs no restart."""

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.renewed: dict[str, str] = {}        # dead token -> its replacement, if the file could not be saved
        self._stamp, self._cached = None, None

    def load(self) -> dict:
        with self.lock:
            if not self.path.exists():
                self._write(TEMPLATE)
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
            if stamp != self._stamp:
                self._cached, self._stamp = self._parse(), stamp
            c = dict(self._cached)
            c["dhan"] = self.renewed.get(c["dhan"], c["dhan"])
            return c

    def _parse(self) -> dict:
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read(self.path, encoding="utf-8-sig")
        except (configparser.Error, UnicodeDecodeError) as e:
            raise ConfigError(f"config.ini could not be read ({type(e).__name__}). Keep one 'name = value' "
                              "per line under its [section].") from None
        get = lambda s, k, d="": cp.get(s, k, fallback=d).strip().strip("\"'")  # noqa: E731
        names = [n.strip().upper() for n in get("alerts", "indices", ", ".join(INDICES)).split(",")]
        return {"dhan": get("dhan", "access_token"),
                "renew": get("dhan", "auto_renew", "yes").lower() not in ("no", "false", "0", "off"),
                "bot": get("telegram", "bot_token"), "chat": get("telegram", "chat_id"),
                "indices": [n for n in INDICES if n in names], "widths": _widths(get("alerts", "strikes", "3"))}

    def save(self, changes: dict):
        """{("dhan", "access_token"): "..."}; only those lines change, comments stay."""
        for k, v in changes.items():
            if k not in KEYS:
                raise ConfigError(f"unknown setting {k}")
            if re.search(r"[\r\n\x00]", v):
                raise ConfigError("a setting must be one line")
        with self.lock:
            old = self.path.read_text(encoding="utf-8-sig") if self.path.exists() else TEMPLATE
            for (section, name), value in changes.items():
                old = _set(old, section, name, value)
            self._write(old)
            self._stamp = None

    def _write(self, body: str):
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)      # readable by this user only
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        for left in range(9, -1, -1):
            try:
                return os.replace(tmp, self.path)
            except PermissionError:                   # Windows: an antivirus is looking at the file for a moment
                if not left:
                    raise
                time.sleep(0.1)


def _widths(s: str) -> dict:
    """"3" or "NIFTY 3, SENSEX 2" -> strikes each side per index; anything unreadable is 3."""
    clamp = lambda v: min(5, max(1, int(v)))  # noqa: E731
    if re.fullmatch(r"\d+", s):
        return {n: clamp(s) for n in INDICES}
    own = {n.upper(): clamp(v) for n, v in re.findall(r"([A-Za-z]+)\s+(\d+)", s)}
    return {n: own.get(n, 3) for n in INDICES}


def _set(body: str, section: str, name: str, value: str) -> str:
    lines, inside, end = body.splitlines(), False, None
    for i, line in enumerate(lines):
        m = re.match(r"\s*\[(.+?)\]", line)
        if m:
            inside = m.group(1).strip().lower() == section
            if inside:
                end = i + 1
        elif inside and re.match(rf"\s*{name}\s*[=:]", line, re.I):
            lines[i] = f"{name} = {value}"
            return "\n".join(lines) + "\n"
        elif inside and line.strip():
            end = i + 1
    if end is None:
        lines += ["", f"[{section}]"]
        end = len(lines)
    lines.insert(end, f"{name} = {value}")
    return "\n".join(lines) + "\n"
