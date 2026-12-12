"""HTTP API (REST + Server-Sent Events) and the bundled web client (section 11)."""

from __future__ import annotations

import asyncio
import json
import logging
from importlib import resources
from pathlib import Path

from aiohttp import web

from .admin import AdminAuth, h_report
from .calendar import iso
from .clients import client_ip
from .redact import LogRing, Scrubber, literals_from
from .service import Service

log = logging.getLogger(__name__)

SERVICE_KEY = web.AppKey("service", Service)


def _json(data, status: int = 200) -> web.Response:
    return web.Response(text=json.dumps(data, ensure_ascii=False, default=str), status=status,
                        content_type="application/json", headers={"Cache-Control": "no-store"})


@web.middleware
async def _preflight_middleware(request: web.Request, handler):
    if request.method == "OPTIONS" and request.path.startswith("/api/"):
        return web.Response(status=204)
    return await handler(request)


def _cors_on_prepare(origins: list[str]):
    """CORS headers, added as each response's headers go out: a middleware is too late for the
    event stream, which sends its headers from inside the handler."""
    allow_all = "*" in origins

    async def on_prepare(request: web.Request, resp: web.StreamResponse) -> None:
        origin = request.headers.get("Origin")
        if origin and (allow_all or origin in origins) and not request.path.startswith("/api/v1/admin"):
            resp.headers["Access-Control-Allow-Origin"] = "*" if allow_all else origin
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
            if not allow_all:
                resp.headers["Vary"] = "Origin"

    return on_prepare


def web_root(cfg) -> Path | None:
    wr = cfg.server.get("web_root")
    if wr == "":
        return None
    if wr:
        return Path(wr)
    return Path(str(resources.files("shabbat_elevator_tracker") / "web"))


@web.middleware
async def _revalidate_static(request: web.Request, handler):
    """Web files: caches (browsers, Cloudflare) must check with us before reusing a copy.

    Without a Cache-Control header a CDN may keep app.js for hours, so after an update
    the page would mix new HTML with old scripts. no-cache still allows 304 replies.

    Cloudflare still caches scripts and styles and, with its default "Browser Cache TTL",
    replaces our header with `max-age=14400` for the visitor, which kept phones on an old
    version for hours. `CDN-Cache-Control: no-store` tells it not to cache these at all, so
    our header reaches the browser unchanged.
    """
    resp = await handler(request)
    if not request.path.startswith("/api/") and "Cache-Control" not in resp.headers:
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["CDN-Cache-Control"] = "no-store"
    return resp


_COUNTED = {"/": "page", "/index.html": "page", "/api/v1/state": "state", "/api/v1/stream": "stream"}


def _count_clients_middleware(service: Service):
    @web.middleware
    async def count(request: web.Request, handler):
        kind = _COUNTED.get(request.path)
        if kind and request.method == "GET" and service.clients:
            try:
                ip = client_ip(request.remote, request.headers.get("CF-Connecting-IP"))
                service.clients.record(request.headers.get("User-Agent", ""), ip, kind, service.clock.now())
            except Exception:  # noqa: BLE001
                log.debug("client not counted", exc_info=True)
        return await handler(request)

    return count


def create_app(service: Service) -> web.Application:
    cfg = service.cfg
    app = web.Application(middlewares=[_preflight_middleware, _revalidate_static,
                                       _count_clients_middleware(service)])
    app.on_response_prepare.append(_cors_on_prepare(list(cfg.server["cors_origins"])))
    app[SERVICE_KEY] = service
    app["service"] = service
    app["admin_auth"] = AdminAuth(cfg)
    r = app.router
    r.add_get("/api/v1/state", h_state)
    r.add_get("/api/v1/health", h_health)
    r.add_get("/api/v1/floors/{floor}", h_floor)
    r.add_get("/api/v1/stream", h_stream)
    r.add_get("/api/v1/calendar", h_calendar)
    r.add_get("/api/v1/events", h_events)
    r.add_get("/api/v1/config/public", h_config)
    r.add_get("/api/v1/admin/report", h_report)
    if cfg.server["expose_debug"]:
        r.add_get("/api/v1/debug", h_debug)
    if cfg.server["allow_manual_sync"]:
        r.add_post("/api/v1/sync", h_sync)
    r.add_get("/phone/tracker.zip", h_phone_bundle)
    root = web_root(cfg)
    if root and root.exists():
        async def index(_req):
            return web.FileResponse(root / "index.html", headers={"Cache-Control": "no-cache"})

        r.add_get("/", index)
        r.add_static("/", root, show_index=False, append_version=False)
    return app


async def h_phone_bundle(request: web.Request) -> web.Response:
    """The tracker's Python code for a phone running it in the browser (web/phone.js)."""
    from .phonebundle import bundle

    data, etag = bundle()
    headers = {"ETag": etag, "Cache-Control": "no-cache", "CDN-Cache-Control": "no-store"}
    if request.headers.get("If-None-Match") == etag:
        return web.Response(status=304, headers=headers)
    return web.Response(body=data, content_type="application/zip", headers=headers)


async def h_state(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE_KEY].state())


async def h_health(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE_KEY].health())


async def h_floor(request: web.Request) -> web.Response:
    svc = request.app[SERVICE_KEY]
    try:
        return _json(svc.floor_state(request.match_info["floor"]))
    except KeyError:
        return _json({"error": "unknown_floor"}, 404)


async def h_calendar(request: web.Request) -> web.Response:
    svc = request.app[SERVICE_KEY]
    try:
        days = max(1, min(400, int(request.query.get("days", "30"))))
    except ValueError:
        return _json({"error": "bad_days"}, 400)
    return _json(svc.calendar_view(days))


async def h_events(request: web.Request) -> web.Response:
    svc = request.app[SERVICE_KEY]
    try:
        limit = max(1, min(1000, int(request.query.get("limit", "100"))))
    except ValueError:
        return _json({"error": "bad_limit"}, 400)
    return _json(svc.events_view(limit))


async def h_config(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE_KEY].cfg.public())


async def h_debug(request: web.Request) -> web.Response:
    return _json(request.app[SERVICE_KEY].debug_info())


async def h_sync(request: web.Request) -> web.Response:
    svc = request.app[SERVICE_KEY]
    try:
        body = await request.json()
    except (ValueError, json.JSONDecodeError):
        body = {}
    floor = str(body.get("floor", svc.cfg.anchor["floor"]))
    event = body.get("event", "arrive")
    if event not in ("arrive", "depart"):
        return _json({"error": "event must be arrive or depart"}, 400)
    at = body.get("at")
    at_s = float(at) / 1000 if at is not None else svc.clock.now()
    try:
        anchor = svc.manual_sync(floor, event, at_s)
    except KeyError:
        return _json({"error": "floor_not_on_route"}, 404)
    return _json({"ok": True, "anchor_time": iso(anchor)})


async def h_stream(request: web.Request) -> web.StreamResponse:
    svc = request.app[SERVICE_KEY]
    resp = web.StreamResponse(headers={
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })
    await resp.prepare(request)
    q = svc.subscribe()

    async def send(event: str, data) -> None:
        payload = json.dumps(data, ensure_ascii=False, default=str)
        await resp.write(f"event: {event}\ndata: {payload}\n\n".encode())

    try:
        await resp.write(b"retry: 5000\n\n")
        await send("state", svc.state())
        while not svc.closing:
            try:
                await asyncio.wait_for(q.get(), timeout=15)
                if svc.closing:
                    break
                while not q.empty():
                    q.get_nowait()
                await send("state", svc.state())
            except TimeoutError:
                await send("ping", {"server_time": iso(svc.clock.now())})
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        svc.unsubscribe(q)
    return resp


async def run_server(service: Service) -> None:
    cfg = service.cfg
    app = create_app(service)
    ring = None
    if app["admin_auth"].active:  # keep a scrubbed tail of the log for the report
        ring = LogRing(Scrubber(literals_from(cfg)))
        service.log_ring = ring
        logging.getLogger().addHandler(ring)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5.0)
    await runner.setup()
    site = web.TCPSite(runner, cfg.server["host"], int(cfg.server["port"]))
    await service.start()
    await site.start()
    log.info("listening on http://%s:%s", cfg.server["host"], cfg.server["port"])
    try:
        await asyncio.Event().wait()
    finally:
        if ring:
            logging.getLogger().removeHandler(ring)
        service.begin_shutdown()
        await service.stop()
        await runner.cleanup()
