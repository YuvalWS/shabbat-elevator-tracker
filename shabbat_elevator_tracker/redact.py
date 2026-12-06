"""Keeping the machine's details out of the admin report.

The report (`report.py`) is read over the internet by a scheduled cloud routine. Its numbers come
from a fixed list of fields; the only free text in it is a short tail of the service's own log
lines, and those go through `Scrubber` here:

1. known literals are replaced first: the host name, the audio source's host, the building
   name, the data and config paths, every secret value in the environment;
2. then patterns: URLs, IPv4/IPv6 addresses, MAC addresses, e-mail-like `user@host`, host names
   with a dot, file system paths, long token-like strings, versions;
3. a line that still looks like it carries one of those is dropped, and counted.

This is a safety net, not the only line of defence: the report contains no raw log by design
and the log lines kept are the service's own sentences (`sync: ...`, warnings). Tests feed
hostile text and check nothing survives.
"""

from __future__ import annotations

import logging
import os
import re
import socket
from collections import deque
from urllib.parse import urlsplit

MAX_LINE = 240

_URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.\-]*://\S*")
_MAC = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?(?![\w.]*\w)")
_IPV6 = re.compile(r"(?<![\w:])(?:(?:[0-9A-Fa-f]{1,4}:){7}[0-9A-Fa-f]{1,4}|(?:[0-9A-Fa-f]{0,4}:){1,6}:[0-9A-Fa-f]{0,4})(?![\w:])")
_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)*")
_USERAT = re.compile(r"\b\w+@\S+")
_HOST = re.compile(r"\b(?:[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}\b")
_WINPATH = re.compile(r"\b[A-Za-z]:\\\S*")
_PATH = re.compile(r"(?:^|(?<=[\s\"'(=\[,;:]))/[\w.@+~\-]+(?:/[\w.@+~\-]*)*")
_TOKEN = re.compile(r"\b(?=[A-Za-z0-9_\-]*\d)[A-Za-z0-9_\-]{24,}\b|\b[A-Za-z0-9+/]{32,}={0,2}")
_HEXID = re.compile(r"\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
_VERSION = re.compile(r"(?i)\b(?:python|ffmpeg|ffprobe|aiohttp|numpy|scipy|libav\w*|lib\w+|version|v)[ /=:]*v?\d+(?:\.\d+)+[\w.+\-]*")
_SEMVER = re.compile(r"\b\d+\.\d+\.\d+[\w.+\-]*\b")

# What must not be left after scrubbing; a line that still matches is dropped.
_DENY = [
    re.compile(r"://"),
    re.compile(r"@"),
    re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"),
    re.compile(r"(?:[0-9A-Fa-f]{1,4}:){4,}[0-9A-Fa-f]{1,4}|[0-9A-Fa-f]*::[0-9A-Fa-f]+"),
    re.compile(r"(?i)(?<![\w<])/(?:etc|var|opt|usr|home|root|tmp|data|config|mnt|proc|dev|run|srv)\b"),
    re.compile(r"[A-Za-z]:\\"),
    re.compile(r"\.(?:lan|local|home|internal|dev|uk|com|net|org|io)\b"),
    re.compile(r"(?i)\b(?:password|passwd|secret|token|authorization|bearer|apikey|api_key)\s*[=:]\s*\S"),
]


def _host_of(source: str) -> str | None:
    try:
        return urlsplit(source).hostname
    except ValueError:
        return None


def literals_from(cfg, extra: list[str] | None = None) -> list[str]:
    """The strings that identify this installation, from the config and the environment."""
    out: list[str] = list(extra or [])
    try:
        out.append(socket.gethostname())
    except OSError:
        pass
    b = cfg.building.get("name")
    if isinstance(b, dict):
        out += [str(v) for v in b.values()]
    elif b:
        out.append(str(b))
    out += [str(f) for f in cfg.building.get("floors", []) if len(str(f)) > 3]
    src = str(cfg.audio.get("source") or "")
    h = _host_of(src)
    if h:
        out.append(h)
    out.append(src)
    out.append(str(cfg.storage.get("data_dir") or ""))
    for k, v in os.environ.items():
        if v and len(v) >= 6 and any(w in k.upper() for w in ("PASS", "TOKEN", "SECRET", "KEY", "USER", "HEADERS", "SOURCE")):
            out.append(v)
    if os.environ.get("SET_CONFIG"):
        out.append(os.environ["SET_CONFIG"])
    return [x for x in dict.fromkeys(x.strip() for x in out) if len(x) >= 3]


class Scrubber:
    def __init__(self, literals: list[str] | None = None) -> None:
        lits = sorted({x for x in (literals or []) if len(x) >= 3}, key=len, reverse=True)
        self._lit = re.compile("|".join(re.escape(x) for x in lits), re.IGNORECASE) if lits else None
        self.dropped = 0

    def scrub(self, text: str) -> str | None:
        """The text with every identifying detail replaced, or None when it still looks unsafe."""
        s = " ".join(str(text).split())  # one line, no control characters
        s = "".join(ch for ch in s if ch.isprintable())
        if self._lit:
            s = self._lit.sub("<x>", s)
        for rx, to in ((_URL, "<url>"), (_MAC, "<mac>"), (_EMAIL, "<x>"), (_USERAT, "<x>"), (_WINPATH, "<path>"),
                       (_IPV4, "<ip>"), (_IPV6, "<ip>"), (_PATH, "<path>"), (_VERSION, "<ver>"), (_HOST, "<host>"),
                       (_TOKEN, "<token>"), (_HEXID, "<id>"), (_SEMVER, "<ver>")):
            s = rx.sub(to, s)
        s = s[:MAX_LINE]
        if any(rx.search(s) for rx in _DENY):
            self.dropped += 1
            return None
        return s


class LogRing(logging.Handler):
    """Keeps the last few log lines worth showing: warnings and errors, and the sync decisions."""

    def __init__(self, scrubber: Scrubber, size: int = 300) -> None:
        super().__init__(level=logging.INFO)
        self.scrubber = scrubber
        self.lines: deque[tuple[float, str, str]] = deque(maxlen=size)

    @staticmethod
    def wanted(record: logging.LogRecord, msg: str) -> bool:
        return record.levelno >= logging.WARNING or msg.startswith(("sync:", "slot "))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if not self.wanted(record, msg):
                return
            if record.exc_info and record.exc_info[0]:
                msg += f" [{record.exc_info[0].__name__}]"  # the type only: its text may hold paths
            self.lines.append((record.created, record.levelname, msg))
        except Exception:  # noqa: BLE001
            pass  # logging must never break the service

    def tail(self, n: int = 200) -> tuple[list[dict], int]:
        """The last `n` lines, scrubbed at read time, and how many were dropped as unsafe."""
        out, dropped = [], 0
        for t, level, msg in list(self.lines)[-n:]:
            clean = self.scrubber.scrub(msg)
            if clean is None:
                dropped += 1
            else:
                out.append({"at": t, "level": level, "msg": clean})
        return out, dropped
