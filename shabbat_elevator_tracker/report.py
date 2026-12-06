"""The admin report: a health digest of the last weeks, safe to read over the internet.

Everything here is built from a fixed list of fields (numbers, short fixed words, times). There
is no "dump everything" path: no addresses, host names, URLs, paths, versions, camera or
building names, no raw ffmpeg output. The one free-text part is a short tail of the service's own
log lines, scrubbed by `redact.Scrubber`. Whoever reads the report treats it as data.

`GET /api/v1/admin/report` serves it (`admin.py`); `ops/friday-check.md` says how to judge it.
"""

from __future__ import annotations

import re
import shutil
import statistics
from pathlib import Path

from .calendar import iso

REPORT_VERSION = 1
LOG_LINES = 200

# Configuration values the report may show (section -> keys). This list is the whole allow-list.
CONFIG_KEYS = {
    "sync": ["gate_seconds", "confirm_tolerance_seconds", "confirm_min_similarity", "sync_min_similarity",
             "phase_accept_seconds", "phase_accept_duration_tolerance", "quick_lock", "warn_after_missed",
             "pause_after_missed", "pause_after_missed_off", "expected_off", "stale_after_seconds"],
    "detector": ["band_hz", "threshold_db", "release_db", "min_event_seconds", "max_event_seconds"],
    "anchor": ["floor", "sound_before_doors_close_seconds", "offset_seconds"],
    "elevator": ["cycle_seconds", "dwell_seconds"],
    "calendar": ["elevator_window", "israel", "candle_lighting_minutes", "havdalah_minutes"],
    "diagnostics": ["slot_log", "clips", "clip_days", "clip_max_mb", "clip_min_free_percent"],
    "server": ["count_clients", "expose_debug", "allow_manual_sync"],
}


def _num(x, nd: int = 2):
    return None if x is None else round(float(x), nd)


def config_effective(cfg) -> dict:
    out: dict = {}
    for section, keys in CONFIG_KEYS.items():
        src = cfg.raw.get(section) or {}
        out[section] = {k: src[k] for k in keys if k in src}
    return out


def _stream_gaps(events: list[dict], now: float) -> tuple[int, float]:
    """(times the stream was lost, longest time it stayed lost) from the `stream` events."""
    lost_at, n, longest = None, 0, 0.0
    for e in events:
        if e.get("type") != "stream":
            continue
        if e.get("state") == "lost" and lost_at is None:
            lost_at, n = e["at"], n + 1
        elif e.get("state") == "connected" and lost_at is not None:
            longest = max(longest, e["at"] - lost_at)
            lost_at = None
    if lost_at is not None:
        longest = max(longest, now - lost_at)
    return n, longest


def _not_locked_seconds(events: list[dict], start: float, end: float) -> float:
    """Seconds in [start, end] when the engine was not `locked` (from `transition` events)."""
    state = "idle"
    for e in events:
        if e.get("type") == "transition" and e["at"] <= start:
            state = e.get("to", state)
    t, total = start, 0.0
    for e in events:
        if e.get("type") != "transition" or not (start < e["at"] <= end):
            continue
        if state != "locked":
            total += e["at"] - t
        t, state = e["at"], e.get("to", state)
    if state != "locked":
        total += end - t
    return total


def week_summary(span, events: list[dict], now: float, gate: float, threshold_db: float) -> dict:
    ws, we = span.window_start, span.window_end
    end = min(we, now)
    inside = [e for e in events if ws <= e.get("at", 0) <= end]
    of = lambda kind: [e for e in inside if e.get("type") == kind]  # noqa: E731
    locks = [e for e in inside if e.get("type") in ("lock", "rephase")]
    syncs = of("sync")
    errs = [float(e["error_s"]) for e in syncs if e.get("error_s") is not None]
    misses = of("miss")
    pauses = of("pause")
    slots = [e for e in of("slot") if e.get("outcome") == "missed"]
    loud = [e for e in slots if e.get("peak_score_db") is not None and e["peak_score_db"] >= threshold_db]
    unaccepted = [e for e in of("candidate") if e.get("verdict") == "unmatched" and e.get("phase_error_s") is not None
                  and abs(e["phase_error_s"]) <= gate]
    lost, longest = _stream_gaps([e for e in events if ws <= e.get("at", 0) <= end], end)
    return {
        "elevator_window": {"from": iso(ws), "to": iso(we), "complete": we <= now},
        "minutes_to_first_lock": _num((locks[0]["at"] - ws) / 60, 1) if locks else None,
        "locks": len(of("lock")),
        "rephases": len(of("rephase")),
        "syncs": len(syncs),
        "syncs_by_phase_only": sum(1 for e in syncs if e.get("via") == "phase"),
        "timing_error_s": {
            "n": len(errs),
            "median": _num(statistics.median(errs)) if errs else None,
            "spread": _num(statistics.pstdev(errs)) if len(errs) > 1 else None,
            "max_abs": _num(max(abs(x) for x in errs)) if errs else None,
        },
        "misses": len(misses),
        "misses_in_a_row_max": max((int(e.get("missed", 0)) for e in misses), default=0),
        "misses_with_a_loud_sound_nearby": len(loud),
        "pauses_expected_off": sum(1 for e in pauses if e.get("expected_off")),
        "pauses_other": sum(1 for e in pauses if not e.get("expected_off")),
        "unlocks": len(of("unlock")),
        "on_phase_candidates_not_accepted": len(unaccepted),
        "minutes_not_locked": _num(_not_locked_seconds(events, ws, end) / 60, 1),
        "stream_lost_times": lost,
        "stream_longest_gap_s": _num(longest, 0),
        "restarts": len(of("start")),
    }


MAX_ITEMS = 250
_CLIP = re.compile(r"^\d{8}-\d{6}-(?:missed|heard)\.wav$")


def detail_for(span, events: list[dict], now: float, data_dir: Path) -> dict:
    """What happened in one window, event by event (numbers only), for finding out why."""
    ws, end = span.window_start, min(span.window_end, now)
    inside = [e for e in events if ws <= e.get("at", 0) <= end]
    cap = lambda xs: xs[:MAX_ITEMS]  # noqa: E731
    r1 = lambda x: None if x is None else round(float(x), 1)  # noqa: E731
    near_keys = ("offset_s", "duration", "peak_db", "similarity", "ref_sim", "rejected", "verdict")
    slots = [{"at": iso(e["at"]), "expected": iso(e.get("expected")), "missed_in_a_row": e.get("missed"),
              "peak_score_db": e.get("peak_score_db"), "peak_offset_s": e.get("peak_offset_s"),
              "seconds_above_release": e.get("seconds_above_release"), "background_db": e.get("background_db"),
              "threshold_db": e.get("threshold_db"),
              "near": [{k: n.get(k) for k in near_keys} for n in (e.get("near") or [])[:6]]}
             for e in inside if e.get("type") == "slot" and e.get("outcome") == "missed"]
    cand = [{"at": iso(e["at"]), "duration": e.get("duration"), "peak_db": e.get("peak_db"), "verdict": e.get("verdict"),
             "ref_sim": e.get("ref_sim"), "pair_sim": e.get("pair_sim"), "phase_error_s": e.get("phase_error_s"),
             "via": e.get("via")}
            for e in inside if e.get("type") == "candidate" and e.get("verdict") not in ("sync", "duplicate")]
    clips = []
    try:
        for p in sorted((Path(data_dir) / "clips").glob("*.wav")):
            if _CLIP.match(p.name):
                clips.append(p.name)
    except OSError:
        pass
    return {
        "states": cap([{"at": iso(e["at"]), "from": e.get("from"), "to": e.get("to")}
                       for e in inside if e.get("type") == "transition"]),
        "locks": cap([{"at": iso(e["at"]), "kind": e["type"], "source": e.get("source"), "confirmed": e.get("confirmed", True)}
                      for e in inside if e.get("type") in ("lock", "rephase", "unlock")]),
        "pauses": cap([{"at": iso(e["at"]), "missed": e.get("missed"), "expected_off": e.get("expected_off")}
                       for e in inside if e.get("type") == "pause"]),
        "sync_errors_s": cap([[r1((e["at"] - ws) / 60), e["error_s"]] for e in inside
                              if e.get("type") == "sync" and e.get("error_s") is not None]),
        "missed_slots": cap(slots),
        "other_candidates": cap(cand),
        "stream": cap([{"at": iso(e["at"]), "state": e.get("state")} for e in inside if e.get("type") == "stream"]),
        "clip_files": clips[-MAX_ITEMS:],
    }


def disk_info(data_dir: Path) -> dict:
    out: dict = {"free_percent": None, "clips": 0, "clips_mb": 0.0}
    try:
        u = shutil.disk_usage(data_dir)
        out["free_percent"] = _num(100.0 * u.free / u.total, 1)
    except OSError:
        pass
    clips = Path(data_dir) / "clips"
    try:
        files = [p for p in clips.glob("*.wav") if p.is_file()]
        out["clips"] = len(files)
        out["clips_mb"] = _num(sum(p.stat().st_size for p in files) / 1e6, 1)
    except OSError:
        pass
    return out


def build_report(svc, weeks: int = 2, now: float | None = None, detail: bool = False) -> dict:
    now = svc.clock.now() if now is None else now
    weeks = max(1, min(4, int(weeks)))
    cfg = svc.cfg
    events = svc.store.all_events(14, now)
    st = svc.state()
    gate = float(cfg.sync["gate_seconds"])
    thr = float(cfg.detector["threshold_db"])
    stream = svc.ingest.status
    lost, longest = _stream_gaps(events, now)
    spans = []
    if svc.calendar.enabled:
        spans = [s for s in svc.calendar.spans(now - (weeks * 7 + 1) * 86400, weeks * 7 + 1) if s.window_start <= now][-weeks:]
    upcoming = svc.calendar.spans(now, 10)[:2] if svc.calendar.enabled else []
    ring = getattr(svc, "log_ring", None)
    log_lines, log_dropped = ring.tail(LOG_LINES) if ring else ([], 0)
    clients = svc.clients.snapshot() if svc.clients else None
    out = {
        "report_version": REPORT_VERSION,
        "now": {
            "server_time": iso(now),
            "uptime_s": _num(now - svc.started_at, 0),
            "starts_in_14_days": sum(1 for e in events if e.get("type") == "start"),
        },
        "audio": {
            "state": stream.state,
            "seconds_since_audio": _num(now - stream.last_audio_at, 0) if stream.last_audio_at else None,
            "reconnects_total": stream.reconnects_total,
            "lost_times_14_days": lost,
            "longest_gap_14_days_s": _num(longest, 0),
        },
        "tracker": {
            "sync_state": st["sync"]["state"],
            "missed_in_a_row": st["sync"]["missed"],
            "prediction_valid": st["prediction"]["valid"],
            "prediction_reason": st["prediction"]["reason"],
            "degraded": st["prediction"]["degraded"],
            "cycle_seconds": st["cycle"]["seconds"],
            "has_reference_sound": svc.sync.ref_spectrum is not None,
        },
        "calendar": {
            "enabled": svc.calendar.enabled,
            "in_window_now": svc.calendar.in_window(now),
            "next_windows": [{"from": iso(s.window_start), "to": iso(s.window_end),
                              "rest_from": iso(s.start), "rest_to": iso(s.end)} for s in upcoming],
        },
        "config_effective": config_effective(cfg),
        "weeks": [week_summary(s, events, now, gate, thr) for s in spans],
        "clients": None if clients is None else {"today": clients["today"], "history": clients["history"][-14:]},
        "disk": disk_info(svc.store.dir),
        "logs": {"lines": log_lines, "dropped_as_unsafe": log_dropped},
    }
    if detail and spans:
        out["detail_last_window"] = detail_for(spans[-1], events, now, svc.store.dir)
    return out
