"""Why a stop was or was not heard: a per-slot record and short audio clips.

* `slot_report` turns the last minute of detector scores and candidates into one dict for a
  missed slot: how loud the loudest sound near the expected time was (against the 25 dB
  threshold), when, how long it stayed above the release level, the background, and every
  candidate nearby with the reason it was rejected or left unmatched.
* `Diagnostics` keeps the last 100 s of audio in memory (only when clips are on) and writes
  short WAV files for slots during Shabbat. Clips older than `clip_days` are deleted.

Clips are real audio of the building: they stay in the data directory, never in the repository.
"""

from __future__ import annotations

import logging
import shutil
import time
import wave
from collections import deque
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

log = logging.getLogger(__name__)

BUFFER_SECONDS = 100.0
MISS_BEFORE, MISS_AFTER = 20.0, 20.0  # clip around the expected sound of a missed stop
HEARD_BEFORE, HEARD_AFTER = 8.0, 6.0  # ... and around a heard one (after the sound ends)


def slot_report(hist: Iterable[tuple[float, float]], candidates: Iterable[dict], centre: float, gate: float,
                release_db: float, threshold_db: float, background_db: float | None) -> dict:
    """Facts about the window `centre ± gate` (the sound's expected time)."""
    win = [(t, s) for t, s in hist if centre - gate <= t <= centre + gate]
    rep: dict = {"sound_at": round(centre, 1), "gate_s": gate, "threshold_db": threshold_db,
                 "background_db": None if background_db is None else round(background_db, 1)}
    if win:
        pt, ps = max(win, key=lambda x: x[1])
        rep["peak_score_db"] = round(ps, 1)
        rep["peak_offset_s"] = round(pt - centre, 1)
        rep["seconds_above_release"] = round(sum(1 for _t, s in win if s >= release_db) * 0.1, 1)
    else:
        rep["peak_score_db"] = None  # no audio at all in the window (stream gap)
    rep["near"] = [
        {"offset_s": round(c["onset"] - centre, 1), "duration": c.get("duration"), "peak_db": c.get("peak_db"),
         "similarity": c.get("similarity"), "ref_sim": c.get("ref_sim"), "rejected": c.get("rejected"), "verdict": c.get("verdict")}
        for c in candidates if centre - gate - 20 <= c["onset"] <= centre + gate + 20
    ]
    return rep


class Diagnostics:
    def __init__(self, cfg, data_dir: Path, writable: bool) -> None:
        d = cfg.diagnostics
        self.slot_log = bool(d["slot_log"])
        self.mode = str(d["clips"])  # off | misses | all
        self.clip_days = float(d["clip_days"])
        self.max_bytes = float(d["clip_max_mb"]) * 1e6  # 0 = no cap
        self.min_free = float(d["clip_min_free_percent"])
        self._warned_full = False
        self.legacy = bool(cfg.storage.get("save_clips"))  # every candidate, at any time (development)
        self.sr = int(cfg.audio["sample_rate"])
        self.tz = ZoneInfo(cfg.calendar["timezone"])
        self.dir = Path(data_dir) / "clips"
        self.writable = writable
        self._buf: deque[tuple[float, np.ndarray]] = deque()

    @property
    def keeps_audio(self) -> bool:
        return self.writable and (self.mode != "off" or self.legacy)

    def wants(self, outcome: str, in_window: bool | None) -> bool:
        """Should a Shabbat clip be written for this slot outcome (`heard` or `missed`)?"""
        if not self.writable or in_window is False:
            return False
        return self.mode == "all" or (self.mode == "misses" and outcome == "missed")

    def push_audio(self, t_first: float, samples: np.ndarray) -> None:
        if not self.keeps_audio:
            return
        self._buf.append((t_first, samples))
        end = t_first + len(samples) / self.sr
        while self._buf and self._buf[0][0] < end - BUFFER_SECONDS:
            self._buf.popleft()

    def _disk_ok(self) -> bool:
        """Clips must never fill the disk the service itself runs on."""
        try:
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            u = shutil.disk_usage(self.dir.parent)
        except OSError:
            return True
        ok = 100.0 * u.free / u.total >= self.min_free
        if not ok and not self._warned_full:
            log.warning("clips paused: less than %g%% of the disk is free", self.min_free)
        self._warned_full = not ok
        return ok

    def _write(self, path: Path, t0: float, t1: float) -> Path | None:
        if not self._disk_ok():
            return None
        try:
            parts = [x for t, x in self._buf if t0 <= t <= t1]
            if not parts:
                return None
            self.dir.mkdir(parents=True, exist_ok=True)
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.sr)
                for x in parts:
                    w.writeframes(x.tobytes())
            return path
        except OSError as e:
            log.warning("clip not saved: %s", e)
            return None

    def stamp(self, t: float) -> str:
        return datetime.fromtimestamp(t, self.tz).strftime("%Y%m%d-%H%M%S")

    def save_slot(self, outcome: str, t0: float, t1: float, at: float) -> Path | None:
        """A clip of one slot: `YYYYMMDD-HHMMSS-<outcome>.wav` (local time of `at`)."""
        return self._write(self.dir / f"{self.stamp(at)}-{outcome}.wav", t0, t1)

    def save_candidate(self, onset: float, verdict: str | None) -> Path | None:
        return self._write(self.dir / f"{int(onset * 1000)}-{verdict}.wav", onset - 6, onset + 20)

    def purge(self, now: float | None = None) -> int:
        """Delete clips older than `clip_days`; returns how many."""
        if not self.writable or not self.dir.is_dir():
            return 0
        cutoff = (time.time() if now is None else now) - self.clip_days * 86400
        gone = 0
        kept: list[tuple[float, int, Path]] = []
        for p in self.dir.glob("*.wav"):
            try:
                st = p.stat()
                if st.st_mtime < cutoff:
                    p.unlink()
                    gone += 1
                else:
                    kept.append((st.st_mtime, st.st_size, p))
            except OSError:
                pass
        if self.max_bytes:  # over the size cap: the oldest ordinary (heard) clips go first, then the oldest of the rest
            total = sum(size for _m, size, _p in kept)
            for _m, size, p in sorted(kept, key=lambda k: (not k[2].name.endswith("-heard.wav"), k[0])):
                if total <= self.max_bytes:
                    break
                try:
                    p.unlink()
                    total -= size
                    gone += 1
                except OSError:
                    pass
        return gone
