"""Features -> detector -> sync, shared by the live service, replay and calibrate."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable

import numpy as np

from .detector import Candidate, Detector
from .faint import LiveScore, RoundTracker
from .features import FeatureExtractor
from .sync import SyncEngine


class AudioPipeline:
    def __init__(self, cfg, sync: SyncEngine | None,
                 on_candidate: Callable[[Candidate, str | None], None] | None = None) -> None:
        d = cfg.detector
        self.sr = int(cfg.audio["sample_rate"])
        self.features = FeatureExtractor(
            self.sr, tuple(d["band_hz"]), int(d["background_window_seconds"]), float(d["background_percentile"])
        )
        self.detector = Detector.from_config(d)
        smooth = float(d["smooth_seconds"])
        self.faint = LiveScore(self.features.score_bands, smooth, bool(d["minus_room"]), bool(d["beeps"])) if smooth > 0 else None
        self.rounds = RoundTracker(smooth) if smooth > 0 else None
        self.sync = sync
        # other sounds reach the threshold too: one proves nothing, only the rounds together
        self.rounds_only = smooth > 0 and bool(d["rounds_only"])
        self.on_candidate = on_candidate
        self._t0: float | None = None  # epoch time of sample 0 of the session
        self._samples = 0
        self.last_score = 0.0
        self.last_level_db = -120.0
        self.frames_total = 0
        self.score_hist: deque[tuple[float, float]] = deque(maxlen=1200)  # (time, score) for the last 2 min
        # (times, excess) of every frame batch; the phone keeps them to learn an unknown elevator
        self.on_frames: Callable[[np.ndarray, np.ndarray], None] | None = None

    def start_session(self, t0: float) -> None:
        """New contiguous audio session starting at epoch t0 (after a gap or reconnect)."""
        self.features.reset()
        for c in self.detector.flush():
            self._handle(c, t0)
        self.detector.reset()
        if self.faint:
            self.faint.reset()
        self._t0 = t0
        self._samples = 0
        self.features.set_frame_index(0)

    def background_db(self) -> float | None:
        """Mean background level in the detector band (dB), if known."""
        bg = self.features._background
        if bg is None:
            return None
        return float(np.mean(bg[self.features.score_bands]))

    @property
    def session_time(self) -> float | None:
        """Epoch time just after the last sample pushed."""
        if self._t0 is None:
            return None
        return self._t0 + self._samples / self.sr

    def push(self, samples: np.ndarray, now: float | None = None) -> list[Candidate]:
        if self._t0 is None:
            raise RuntimeError("start_session() first")
        self._samples += len(samples)
        batch = self.features.push(samples)
        if len(batch) == 0:
            return []
        idx = np.arange(batch.first_index, batch.first_index + len(batch))
        times = self._t0 + (idx * self.features.hop + self.features.win / 2) / self.sr
        score, seen, heard = batch.score, batch.excess, times
        if self.faint:
            score, seen = self.faint.push(batch.excess)
            heard = times - self.faint.delay
        self.last_score = float(score[-1])
        self.last_level_db = float(batch.level_db[-1])
        self.frames_total += len(batch)
        self.score_hist.extend(zip(heard.tolist(), score.tolist(), strict=True))
        if self.on_frames:
            self.on_frames(times, batch.excess)
        cands = self.detector.push(heard, score, seen)
        t_now = now if now is not None else float(times[-1])
        for c in cands:
            self._handle(c, t_now)
        if self.rounds:
            self.rounds.push(heard, score)
            self.rounds.push_room(times, batch.excess)
            if self.sync:
                self.sync.audible = self.rounds.audible
            if self.sync and self.rounds.due(t_now):
                found = self.rounds.locate(self.sync.cycle)
                if found:
                    self.sync.rounds(found, t_now)
        return cands

    def _handle(self, c: Candidate, now: float) -> None:
        verdict = self.sync.candidate(c, now) if self.sync and not self.rounds_only else None
        if self.on_candidate:
            self.on_candidate(c, verdict)
