"""The log: what happened, counted by source, with tokens removed.

A WARNING fixed itself. An ERROR needed help or lost something.
"""
from __future__ import annotations

import datetime as dt
import json
import threading
from collections import Counter, deque
from pathlib import Path

from .rule import IST

SOURCES = ("charts", "prices", "telegram", "app")
MAX_BYTES = 5_000_000


class Journal:
    def __init__(self, path: Path | None = None, clock=lambda: dt.datetime.now(IST), echo=False):
        self.path, self.clock, self.echo = path, clock, echo
        self.lock = threading.Lock()
        self.recent: deque = deque(maxlen=500)
        self.counts: Counter = Counter()          # (source, level) today
        self.latest: dict = {}                    # source -> newest warning or error today
        self.day = clock().date()
        self.secrets: set[str] = set()
        if path and path.exists():                # a restart keeps today's counts
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    e = json.loads(line)
                    if e["at"][:10] == str(self.day):
                        self.recent.append(e)
                        self.counts[(e["source"], e["level"])] += 1
                        if e["level"] != "info":
                            self.latest[e["source"]] = e
                except (ValueError, KeyError, TypeError):
                    continue

    def hide(self, *secrets: str):
        """These strings never reach the log."""
        with self.lock:
            self.secrets |= {s for s in secrets if s and len(s) >= 6}

    def clean(self, s: str) -> str:
        for x in sorted(self.secrets, key=len, reverse=True):
            s = s.replace(x, "[hidden]")
        return s

    def add(self, level: str, source: str, msg: str):
        now = self.clock()
        with self.lock:
            self._roll(now.date())
            e = {"at": now.isoformat(timespec="seconds"), "level": level, "source": source, "msg": self.clean(str(msg))}
            self.recent.append(e)
            self.counts[(source, level)] += 1
            if level != "info":
                self.latest[source] = e
            if self.echo:
                print(e["at"][11:19], level.upper() if level != "info" else "", e["msg"], flush=True)
            if self.path:
                try:
                    if self.path.exists() and self.path.stat().st_size > MAX_BYTES:
                        self.path.replace(self.path.with_suffix(".old.jsonl"))
                    with self.path.open("a", encoding="utf-8") as f:
                        f.write(json.dumps(e) + "\n")
                except OSError:
                    pass                          # a full disk must not stop the alerts

    def _roll(self, day: dt.date):
        if day != self.day:
            self.day = day
            self.counts.clear()
            self.latest.clear()

    def info(self, source, msg): self.add("info", source, msg)
    def warn(self, source, msg): self.add("warning", source, msg)
    def error(self, source, msg): self.add("error", source, msg)

    def today(self) -> dict:
        with self.lock:
            self._roll(self.clock().date())
            return {s: {"errors": self.counts[(s, "error")], "warnings": self.counts[(s, "warning")]} for s in SOURCES}

    def newest(self) -> dict:
        with self.lock:
            self._roll(self.clock().date())
            return dict(self.latest)

    def size(self) -> int:
        try:
            return self.path.stat().st_size if self.path else 0
        except OSError:
            return 0

    def entries(self, n: int = 200, problems: bool = False) -> list[dict]:
        with self.lock:
            return [e for e in reversed(self.recent) if not problems or e["level"] != "info"][:n]
