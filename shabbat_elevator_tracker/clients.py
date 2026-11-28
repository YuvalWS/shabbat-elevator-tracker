"""Who uses the site, as counts only: browser x system x kind, per day.

For each request to the page, `/api/v1/state` or `/api/v1/stream` the `User-Agent` is reduced
to a short label (for example `web|Chrome 131|Android`) and a counter is incremented. Nothing
is kept per client: no IP address, no user agent string, no cookie. "Unique" is an estimate
made from a hash of IP + user agent with a random salt; the hashes live in memory only, die at
midnight (or at a restart) and are never written to disk, only the number is.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

KINDS = ("page", "state", "stream")
OTHER = "other|other|other"
MAX_LABELS = 64  # distinct labels per day; the rest count as OTHER
MAX_HASHES = 5000  # distinct clients remembered (in memory) per day
HISTORY_DAYS = 56

_TOOL = re.compile(r"bot|crawl|spider|monitor|uptime|curl|wget|python|aiohttp|requests|httpx|go-http|java/|okhttp|node",
                   re.I)


def _major(ua: str, pattern: str) -> str:
    m = re.search(pattern, ua)
    return m.group(1) if m else ""


def classify(ua: str) -> str:
    """`kind|browser|system`, short and bounded, from any user agent string."""
    ua = (ua or "").strip()[:400]
    if not ua:
        return "unknown|-|-"
    if "HomeAssistant" in ua:
        ver = _major(ua, r"HomeAssistant/([\d.]+)")
        return f"ha|HomeAssistant {ver}".rstrip() + "|-"
    if "iPhone" in ua or "iPad" in ua or "iPod" in ua:
        system = "iOS"
    elif "Android" in ua:
        system = "Android"
    elif "Windows" in ua:
        system = "Windows"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        system = "macOS"
    elif "CrOS" in ua:
        system = "ChromeOS"
    elif "Linux" in ua or "X11" in ua:
        system = "Linux"
    else:
        system = "other"
    for name, pat in (
        ("Edge", r"(?:Edg|EdgA|EdgiOS)/(\d+)"),
        ("Opera", r"OPR/(\d+)"),
        ("Samsung", r"SamsungBrowser/(\d+)"),
        ("Firefox", r"(?:Firefox|FxiOS)/(\d+)"),
        ("Chrome", r"(?:Chrome|CriOS)/(\d+)"),
        ("Safari", r"Version/(\d+)[\d.]* .*Safari/"),
    ):
        m = re.search(pat, ua)
        if m:
            return f"web|{name} {m.group(1)}|{system}"
    if _TOOL.search(ua):
        return "tool|" + re.sub(r"[^A-Za-z0-9._-]", "", ua.split("/")[0])[:24] + "|-"
    return f"web|other|{system}"


def client_ip(peer: str | None, forwarded: str | None) -> str:
    """The visitor's address: the tunnel's `CF-Connecting-IP`, trusted only when the request
    comes from this machine or the LAN (that is where the tunnel connects from)."""
    peer = peer or ""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if forwarded and (addr.is_loopback or addr.is_private):
        return forwarded.strip()[:64]
    return peer


class ClientStats:
    def __init__(self, path: Path | None, tz: str = "UTC", on_day_end: Callable[[dict], None] | None = None,
                 flush_seconds: float = 300.0) -> None:
        self.path = path
        self.tz = ZoneInfo(tz)
        self.on_day_end = on_day_end
        self.flush_seconds = flush_seconds
        self.day: str | None = None
        self.labels: dict[str, dict[str, int]] = {}
        self.history: list[dict] = []
        self._salt = secrets.token_bytes(16)
        self._seen: set[bytes] = set()
        self._new: dict[str, int] = {}  # unique clients per label since this process started
        self._base: dict[str, int] = {}  # ... and what an earlier process counted the same day
        self._dirty = False
        self._last_flush = 0.0
        self._load()

    # ---------------------------------------------------------------- storage
    def _load(self) -> None:
        if not self.path:
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.day = d.get("day")
        self.labels = {k: {x: int(v.get(x, 0)) for x in (*KINDS, "unique")} for k, v in (d.get("labels") or {}).items()}
        self._base = {k: v["unique"] for k, v in self.labels.items()}
        self.history = list(d.get("history") or [])[-HISTORY_DAYS:]

    def flush(self, now: float = 0.0) -> None:
        self._last_flush = now
        self._dirty = False
        if not self.path:
            return
        tmp = self.path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps({"day": self.day, "labels": self.labels, "history": self.history}),
                           encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("cannot save client counts: %s", e)

    # ---------------------------------------------------------------- counting
    def _today(self, now: float) -> str:
        return datetime.fromtimestamp(now, self.tz).strftime("%Y-%m-%d")

    def _roll(self, today: str, now: float) -> None:
        if self.day and self.labels:
            summary = self.summary()
            self.history = [*self.history, summary][-HISTORY_DAYS:]
            if self.on_day_end:
                try:
                    self.on_day_end(summary)
                except Exception:  # noqa: BLE001
                    log.exception("client summary not stored")
        self.day = today
        self.labels = {}
        self._seen = set()
        self._new = {}
        self._base = {}
        self._salt = secrets.token_bytes(16)
        self.flush(now)

    def record(self, ua: str, ip: str, kind: str, now: float) -> None:
        if kind not in KINDS:
            return
        today = self._today(now)
        if today != self.day:
            self._roll(today, now)
        label = classify(ua)
        if label not in self.labels and len(self.labels) >= MAX_LABELS:
            label = OTHER
        c = self.labels.setdefault(label, dict.fromkeys((*KINDS, "unique"), 0))
        c[kind] += 1
        h = hashlib.blake2b((ip + "\0" + (ua or "")).encode("utf-8", "replace"), key=self._salt, digest_size=8).digest()
        if h not in self._seen and len(self._seen) < MAX_HASHES:
            self._seen.add(h)
            self._new[label] = self._new.get(label, 0) + 1
        # after a restart the day's earlier count is a floor: the hashes are gone
        c["unique"] = max(self._base.get(label, 0), self._new.get(label, 0))
        self._dirty = True

    def tick(self, now: float) -> None:
        """Called every second: closes the day at midnight and saves now and then."""
        today = self._today(now)
        if self.day is not None and today != self.day:
            self._roll(today, now)
        elif self._dirty and now - self._last_flush >= self.flush_seconds:
            self.flush(now)

    # ---------------------------------------------------------------- output
    def summary(self) -> dict:
        total = {k: sum(c[k] for c in self.labels.values()) for k in (*KINDS, "unique")}
        return {"day": self.day, "total": total,
                "labels": {k: dict(v) for k, v in sorted(self.labels.items(), key=lambda kv: -kv[1]["stream"])}}

    def snapshot(self) -> dict:
        return {"today": self.summary(), "history": self.history}
