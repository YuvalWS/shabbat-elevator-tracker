"""Read-only admin report endpoint, guarded by a bearer token from the environment.

`GET /api/v1/admin/report?weeks=2` with `Authorization: Bearer <token>`. Anything wrong (no
token configured, no header, wrong token, switched off) is answered with the same plain 404, so
the route does not announce itself. The token is read from `SET_ADMIN_TOKEN` (and, to rotate
without a gap, `SET_ADMIN_TOKEN_NEXT`), never from the config file, and must be at least 32
characters. It is compared in constant time. A wrong guess costs the caller half a second and
one rate-limited log line (no token material), a right one is never delayed or locked out.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import time

from aiohttp import web

from .report import build_report

log = logging.getLogger(__name__)

MIN_TOKEN_CHARS = 32
ENV_NAMES = ("SET_ADMIN_TOKEN", "SET_ADMIN_TOKEN_NEXT")


def _digest(s: str) -> bytes:
    return hashlib.sha256(s.encode("utf-8")).digest()


class AdminAuth:
    def __init__(self, cfg, env: dict | None = None) -> None:
        env = os.environ if env is None else env
        self.enabled = bool(cfg.admin.get("enabled", True))
        self._digests = [_digest(env[n].strip()) for n in ENV_NAMES if len(env.get(n, "").strip()) >= MIN_TOKEN_CHARS]
        self._last_log = 0.0
        self.rejected = 0

    @property
    def active(self) -> bool:
        return self.enabled and bool(self._digests)

    def check(self, header: str | None) -> bool:
        if not self.active or not header or not header.startswith("Bearer "):
            return False
        d = _digest(header[7:].strip())
        ok = False
        for known in self._digests:  # no early exit: the time does not tell which token matched
            ok |= hmac.compare_digest(d, known)
        return ok

    def note_rejected(self) -> None:
        self.rejected += 1
        now = time.monotonic()
        if now - self._last_log > 60:
            self._last_log = now
            log.warning("admin: a report request was rejected (%d so far)", self.rejected)


def not_found() -> web.Response:
    return web.Response(status=404, text="404: Not Found", headers={"Cache-Control": "no-store"})


async def h_report(request: web.Request) -> web.Response:
    app = request.app
    auth: AdminAuth = app["admin_auth"]
    if not auth.check(request.headers.get("Authorization")):
        if auth.active:  # a wrong guess is slow and logged; nothing is logged when the feature is off
            auth.note_rejected()
            await asyncio.sleep(0.5)
        return not_found()
    try:
        weeks = int(request.query.get("weeks", "2"))
    except ValueError:
        weeks = 2
    svc = app["service"]
    detail = request.query.get("detail") in ("1", "true")
    return web.Response(text=json.dumps(build_report(svc, weeks, detail=detail), ensure_ascii=False, default=str),
                        content_type="application/json", headers={"Cache-Control": "no-store"})
