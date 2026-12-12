"""The running service: ingest -> pipeline -> sync, calendar, state, change notification."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from . import API_VERSION, __version__
from .calendar import ShabbatCalendar, iso
from .clients import ClientStats
from .clock import Clock, RealClock, ScaledClock
from .config import Config
from .diagnostics import (
    HEARD_AFTER,
    HEARD_BEFORE,
    MISS_AFTER,
    MISS_BEFORE,
    Diagnostics,
    slot_report,
)
from .ingest import AudioIngest, PushIngest, StreamStatus
from .model import next_arrival, next_arrivals, position, scaled, timeline_from_config
from .pipeline import AudioPipeline
from .store import StateStore
from .sync import OffHours, SyncEngine, SyncParams

log = logging.getLogger(__name__)

NOTIFY_TYPES = {"lock", "sync", "rephase", "pause", "transition", "miss"}


def ms(t: float | None) -> int | None:
    return None if t is None else int(round(t * 1000))


class Service:
    def __init__(self, cfg: Config, clock: Clock | None = None, store: StateStore | None = None) -> None:
        self.cfg = cfg
        rate = float(cfg.server["dev_clock_speed"])
        self.clock = clock or (ScaledClock(rate) if rate != 1.0 else RealClock())
        self.debug = bool(cfg.server["expose_debug"])
        self.base_timeline = timeline_from_config(cfg)
        for w in self.base_timeline.warnings:
            log.warning("%s", w)
        self.calendar = ShabbatCalendar.from_config(cfg)
        self.store = store or StateStore(cfg.storage["data_dir"], int(cfg.storage["event_log_days"]))
        self.sync = SyncEngine(SyncParams.from_config(cfg), on_event=self._on_event)
        self.pipeline = AudioPipeline(cfg, self.sync, on_candidate=self._on_candidate)
        if cfg.audio.get("source") == "push":  # the phone page feeds timestamped audio itself
            self.ingest = PushIngest(cfg.audio, self.clock, self._on_audio, self._on_status)
        else:
            self.ingest = AudioIngest(cfg.audio, self.clock, self._on_audio, self._on_status,
                                      tz=cfg.calendar["timezone"], data_dir=cfg.storage["data_dir"])
        self.started_at = self.clock.now()
        self.clients = ClientStats(
            self.store.dir / "clients.json" if self.store.writable else None, cfg.calendar["timezone"],
            on_day_end=lambda s: self.store.add_event({"type": "clients", "at": self.clock.now(), **s}),
        ) if cfg.server["count_clients"] else None
        self._subscribers: set[asyncio.Queue] = set()
        self.closing = False  # set when the process is shutting down: live streams end
        self._last_sig = None
        self._tasks: list[asyncio.Task] = []
        self.candidates: deque[dict] = deque(maxlen=20)
        self.diag = Diagnostics(cfg, self.store.dir, self.store.writable)
        self._tz = ZoneInfo(cfg.calendar["timezone"])
        self.off_hours = OffHours.from_config(cfg)
        self.version = 0
        snap = self.store.load_state()
        if snap:
            if str(cfg.audio.get("source") or "").startswith("loop:"):
                # a loop restarts at loop_start, so the saved phase means nothing: keep only
                # what was learned about the elevator
                snap = {"cycle": snap.get("cycle"), "ref_spectrum": snap.get("ref_spectrum")}
            self.sync.restore(snap, self.clock.now())

    # ------------------------------------------------------------ callbacks
    def _on_event(self, ev: dict) -> None:
        self.store.add_event(ev)
        self._log_event(ev)
        if ev["type"] in ("lock", "sync", "rephase", "pause"):
            self.store.save_state(self.sync.snapshot())
        if ev["type"] in NOTIFY_TYPES:
            self._maybe_notify(force=ev["type"] in ("sync", "lock", "rephase"))
        if ev["type"] == "miss":
            self._on_miss(ev)

    def _hms(self, t: float | None) -> str:
        return "-" if t is None else datetime.fromtimestamp(t, self._tz).strftime("%H:%M:%S")

    def _log_event(self, ev: dict) -> None:
        """One readable journal line for what the sync engine decided."""
        kind = ev["type"]
        p = self.sync.p
        if kind in ("lock", "rephase"):
            log.info("sync: %s at %s (%s%s)", kind, self._hms(ev.get("anchor_time")), ev.get("source"),
                     "" if ev.get("confirmed", True) else ", unconfirmed")
        elif kind == "unlock":
            log.info("sync: dropped the unconfirmed lock, the next stop (expected %s) was not heard",
                     self._hms(ev.get("expected")))
        elif kind == "pause":
            log.info("sync: paused after %d missed stops%s; listening for the elevator to start again",
                     ev.get("missed", 0), " (expected off hours)" if ev.get("expected_off") else "")
        elif kind == "miss":
            n = ev.get("missed", 0)
            log.log(logging.WARNING if p.warn_after_missed and n == p.warn_after_missed else logging.INFO,
                    "sync: stop expected %s was not heard (%d in a row; warns at %d, pauses at %d)",
                    self._hms(ev.get("expected")), n, p.warn_after_missed, self.sync.pause_limit())
        elif kind == "transition":
            log.info("sync: %s -> %s", ev.get("from"), ev.get("to"))

    def _on_miss(self, ev: dict) -> None:
        """Why was the stop not heard? One `slot` event, and a clip of the minute if wanted."""
        centre = ev["expected"] + self.sync.p.offset_seconds
        d = self.cfg.detector
        if self.diag.slot_log:
            rep = slot_report(self.pipeline.score_hist, self.candidates, centre, self.sync.p.gate_seconds,
                              float(d["release_db"]), float(d["threshold_db"]), self.pipeline.background_db())
            self.store.add_event({"type": "slot", "at": ev["at"], "outcome": "missed", "expected": ev["expected"],
                                  "missed": ev.get("missed"), **rep})
            near = [c for c in rep["near"] if not c["rejected"] or c["rejected"] != "short"]
            log.info("slot %s: loudest sound %s dB (threshold %g) %s s from the expected time, %d candidate(s) nearby%s",
                     self._hms(centre), rep.get("peak_score_db"), float(d["threshold_db"]), rep.get("peak_offset_s"),
                     len(rep["near"]), "" if not near else " (" + ", ".join(
                         f"{c['verdict'] or c['rejected']} {c['duration']}s" for c in near[:3]) + ")")
        if self.diag.wants("missed", self.calendar.in_window(ev["at"])):
            self.diag.save_slot("missed", centre - MISS_BEFORE, centre + MISS_AFTER, centre)

    def _on_candidate(self, cand, verdict) -> None:
        self.candidates.append(cand.as_dict())
        if self.diag.legacy:
            self.diag.save_candidate(cand.onset, cand.verdict)
        if verdict in ("sync", "lock", "rephase", "quick_lock") and self.diag.wants(
                "heard", self.calendar.in_window(self.clock.now())):
            t0, t1 = cand.onset - HEARD_BEFORE, cand.onset + cand.duration + HEARD_AFTER
            try:  # wait for the audio after the sound to arrive
                asyncio.get_running_loop().call_later(
                    HEARD_AFTER + 2, self.diag.save_slot, "heard", t0, t1, cand.onset)
            except RuntimeError:
                self.diag.save_slot("heard", t0, t1, cand.onset)

    def _on_audio(self, samples: np.ndarray, t_first: float, new_session: bool) -> None:
        if new_session or self.pipeline.session_time is None:
            self.pipeline.start_session(t_first)
        self.pipeline.push(samples, now=self.clock.now())
        self.diag.push_audio(t_first, samples)

    def _on_status(self, status: StreamStatus) -> None:
        self.store.add_event({"type": "stream", "at": self.clock.now(), "state": status.state,
                              "error": status.last_error if status.state == "lost" else None})
        self._maybe_notify()

    # ------------------------------------------------------------ notify
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=10)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def begin_shutdown(self) -> None:
        """End every open `/stream` now; otherwise the server waits for them to time out."""
        self.closing = True
        for q in list(self._subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass  # it has items to read, and will see `closing` after them

    def _signature(self, now: float) -> tuple:
        valid, reason = self.sync.prediction_status(now)
        cal = (self.calendar.in_window(now), self.calendar.issur_melacha(now)) if self.calendar.enabled else None
        return (self.sync.state, self.sync.last_anchor, round(self.sync.cycle, 3), self.sync.missed,
                self.ingest.status.state, valid, reason, cal)

    def _maybe_notify(self, force: bool = False) -> None:
        now = self.clock.now()
        sig = self._signature(now)
        if not force and sig == self._last_sig:
            return
        self._last_sig = sig
        self.version += 1
        for q in list(self._subscribers):
            try:
                q.put_nowait(self.version)
            except asyncio.QueueFull:
                pass

    # ------------------------------------------------------------ loop
    async def start(self) -> None:
        self.store.add_event({"type": "start", "at": self.clock.now()})
        self._tasks = [asyncio.create_task(self.ingest.run(), name="ingest"),
                       asyncio.create_task(self._ticker(), name="ticker")]

    async def stop(self) -> None:
        await self.ingest.stop()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.store.save_state(self.sync.snapshot())
        if self.clients:
            self.clients.flush(self.clock.now())

    def tick(self) -> None:
        now = self.clock.now()
        if self.clients:
            self.clients.tick(now)
        if isinstance(self.ingest, PushIngest):
            self.ingest.check(now)
        stream_ok = self.ingest.status.state == "connected"
        self.sync.tick(now, stream_ok, self.calendar.in_window(now), self.off_hours.active(now))
        self._maybe_notify()

    async def _ticker(self) -> None:
        last_prune = 0.0
        while True:
            try:
                self.tick()
                if time.time() - last_prune > 3600:
                    self.store.prune(self.clock.now())
                    self.diag.purge()
                    self.store.save_state(self.sync.snapshot())
                    last_prune = time.time()
            except Exception:  # noqa: BLE001
                log.exception("tick failed")
            await asyncio.sleep(1.0)

    # ------------------------------------------------------------ state
    def timeline(self):
        return scaled(self.base_timeline, self.sync.cycle) if abs(self.sync.cycle - self.base_timeline.cycle) > 1e-9 else self.base_timeline

    def manual_sync(self, floor: str, event: str, at: float) -> float:
        tl = self.timeline()
        stops = [s for s in tl.stops if s.floor == floor]
        if not stops:
            raise KeyError(floor)
        s = stops[0]
        off = s.arrive if event == "arrive" else s.depart
        anchor = at - off
        self.sync.manual_sync(anchor, self.clock.now())
        self.store.save_state(self.sync.snapshot())
        return anchor

    def state(self) -> dict:
        now = self.clock.now()
        tl = self.timeline()
        valid, reason = self.sync.prediction_status(now)
        degraded = None
        if valid and self.ingest.status.state != "connected":
            degraded = "audio_lost"
        elif valid and self.sync.approximate:
            degraded = "approximate"
        elif valid and not self.sync.confirmed:
            degraded = "unconfirmed"
        anchor = self.sync.last_anchor
        pred: dict = {"valid": valid, "reason": reason, "degraded": degraded, "position": None,
                      "next_arrivals": None}
        if anchor is not None and valid:
            pred["position"] = position(tl, anchor, now)
            pred["next_arrivals"] = {
                f: None if v is None else {
                    "arrive_at": iso(v["arrive_at"]), "arrive_at_ms": ms(v["arrive_at"]),
                    "depart_at": iso(v["depart_at"]), "depart_at_ms": ms(v["depart_at"]),
                    "here_now": "here_until" in v,
                }
                for f, v in next_arrivals(tl, anchor, now).items()
            }
        sync = {
            "state": self.sync.state,
            "last_sync_at": iso(self.sync.last_sync_at),
            "last_sync_at_ms": ms(self.sync.last_sync_at),
            "anchor_floor": self.cfg.anchor["floor"],
            "missed": self.sync.missed,
            "confirmed": self.sync.confirmed if self.sync.locked else None,
            "source": self.sync.source,
            "paused_since": iso(self.sync.paused_since),
        }
        if self.debug:
            sync["pending"] = len(self.sync.pending)
            sync["syncs_total"] = self.sync.syncs_total
            sync["next_expected_at"] = iso(self.sync.expected_next()) if self.sync.locked and anchor else None
        b = self.cfg.building
        out = {
            "api_version": API_VERSION,
            "version": __version__,
            "instance_id": self.store.instance_id,
            "server_time": iso(now),
            "server_time_ms": ms(now),
            "clock_rate": self.clock.rate,
            "building": {"name": b["name"], "floors": b["floors"], "default_floor": b["default_floor"]},
            "stream": self.ingest.status.as_dict(self.debug),
            "sync": sync,
            "cycle": {"seconds": round(self.sync.cycle, 3),
                      "configured_seconds": float(self.cfg.elevator["cycle_seconds"]),
                      "adaptive": bool(self.cfg.elevator["adaptive_cycle"]["enabled"])},
            "timeline": {"anchor_time_ms": ms(anchor), **tl.as_dict()},
            "prediction": pred,
            "calendar": self.calendar.state(now),
            "debug_enabled": self.debug,
        }
        return out

    def floor_state(self, floor: str) -> dict:
        if floor not in self.cfg.building["floors"]:
            raise KeyError(floor)
        now = self.clock.now()
        valid, reason = self.sync.prediction_status(now)
        out = {"floor": floor, "valid": valid, "reason": reason, "server_time": iso(now),
               "next_arrive_at": None, "next_depart_at": None, "here_now": False, "seconds_until": None,
               "on_route": any(s.floor == floor for s in self.base_timeline.stops)}
        if valid and self.sync.last_anchor is not None:
            v = next_arrival(self.timeline(), self.sync.last_anchor, floor, now)
            if v:
                out.update(next_arrive_at=iso(v["arrive_at"]), next_depart_at=iso(v["depart_at"]),
                           here_now="here_until" in v, seconds_until=round(v["arrive_at"] - now, 1),
                           here_until=iso(v.get("here_until")))
        return out

    def calendar_view(self, days: int = 30) -> dict:
        now = self.clock.now()
        if not self.calendar.enabled:
            return {"enabled": False, "spans": [], "server_time": iso(now)}
        return {"enabled": True, "server_time": iso(now),
                "spans": [s.as_dict() for s in self.calendar.spans(now, days)]}

    def events_view(self, limit: int = 100) -> dict:
        evs = self.store.recent_events(limit)
        if not self.debug:
            evs = [e for e in evs if e.get("type") not in ("candidate", "clients", "slot")]
            evs = [{k: v for k, v in e.items() if k != "error"} for e in evs]
        return {"events": [e | {"at_iso": iso(e.get("at"))} for e in evs]}

    def health(self) -> dict:
        return {"ok": True, "version": __version__, "api_version": API_VERSION,
                "instance_id": self.store.instance_id,
                "stream": {"state": self.ingest.status.state},
                "sync": {"state": self.sync.state}}

    def debug_info(self) -> dict:
        now = self.clock.now()
        return {
            "server_time": iso(now),
            "score_db": round(self.pipeline.last_score, 1),
            "frame_level_db": round(self.pipeline.last_level_db, 1),
            "background_db": None if self.pipeline.features._background is None
            else [round(float(x), 1) for x in self.pipeline.features._background],
            "candidates": list(self.candidates)[::-1],
            "pending": [iso(p.t) for p in self.sync.pending],
            "next_expected_at": iso(self.sync.expected_next()) if self.sync.locked and self.sync.last_anchor else None,
            "cycle_history": [{"at": iso(t), "cycle": round(c, 3)} for t, c in self.sync.cycle_history],
            "ffmpeg_stderr_tail": list(self.ingest.status.stderr_tail),
            "stream": self.ingest.status.as_dict(True),
            "sync": {k: v for k, v in self.sync.snapshot().items() if k != "ref_spectrum"},
            "has_reference_sound": self.sync.ref_spectrum is not None,
            "uptime_s": round(now - self.started_at, 1),
            "clients": self.clients.snapshot() if self.clients else None,
        }
