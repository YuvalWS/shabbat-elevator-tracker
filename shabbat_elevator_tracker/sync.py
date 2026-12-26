"""Phase-gated sync state machine (section 9.4).

States: idle, searching, provisional, locked, paused.

A candidate (loud event at the anchor floor) is trusted only if it falls on the expected
phase of an existing lock, or if two candidates confirm each other one to three cycles
apart. A quick lock trusts a single candidate that sounds like the learned anchor sound
and lasts as long as one; it is *unconfirmed* until the next stop is heard on time, and
is dropped if that stop is missed. All times are epoch seconds from the service clock.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from .detector import Candidate, similarity
from .model import timeline_from_config

STATES = ("idle", "searching", "provisional", "locked", "paused")


@dataclass
class _Pending:
    t: float
    duration: float
    spectrum: object  # np.ndarray | None


@dataclass
class SyncParams:
    cycle_seconds: float = 404.4
    gate_seconds: float = 8.0
    confirm_tolerance_seconds: float = 3.0
    confirm_min_similarity: float = 0.90  # spectral correlation of the two candidates
    confirm_max_duration_ratio: float = 1.6
    sync_min_similarity: float = 0.80  # a locked sync must resemble the learned anchor sound
    confirm_window_cycles: int = 3
    warn_after_missed: int = 3  # missed stops before the prediction is marked approximate (0 = never)
    pause_after_missed: int = 6  # missed stops before "paused"
    pause_after_missed_off: int = 1  # ... while the elevator is expected to be off
    stale_after_seconds: float = 7200.0
    adaptive: bool = True
    max_deviation_percent: float = 2.0
    offset_seconds: float = 0.0
    report_delay_seconds: float = 32.0  # latest a candidate with onset in the gate can arrive
    quick_lock: str = "shabbat"  # trust one stop: "shabbat" (in the window only), "always", "off"
    quick_lock_min_similarity: float = 0.95
    quick_lock_min_seconds: float = 5.0
    phase_accept_seconds: float = 3.0  # on-phase within this and the usual length: accepted whatever it sounds like (0 = off)
    phase_accept_duration_tolerance: float = 0.25

    @classmethod
    def from_config(cls, cfg) -> SyncParams:
        s, e = cfg.sync, cfg.elevator
        offset = float(cfg.anchor.get("offset_seconds", 0.0))
        lead = cfg.anchor.get("sound_before_doors_close_seconds")
        if lead is not None:
            # The sound is the buzz that warns the doors are about to close, not the arrival:
            # the arrival is as long before the sound as the doors take to start closing,
            # minus the warning. This replaces offset_seconds.
            offset = timeline_from_config(cfg).stops[0].door_close - float(lead)
        return cls(
            cycle_seconds=float(e["cycle_seconds"]),
            gate_seconds=float(s["gate_seconds"]),
            confirm_tolerance_seconds=float(s.get("confirm_tolerance_seconds", 3.0)),
            confirm_min_similarity=float(s.get("confirm_min_similarity", 0.90)),
            confirm_max_duration_ratio=float(s.get("confirm_max_duration_ratio", 1.6)),
            sync_min_similarity=float(s.get("sync_min_similarity", 0.80)),
            confirm_window_cycles=int(s["confirm_window_cycles"]),
            warn_after_missed=int(s["warn_after_missed"]),
            pause_after_missed=int(s["pause_after_missed"]),
            pause_after_missed_off=int(s["pause_after_missed_off"]),
            stale_after_seconds=float(s["stale_after_seconds"]),
            adaptive=bool(e["adaptive_cycle"]["enabled"]),
            max_deviation_percent=float(e["adaptive_cycle"]["max_deviation_percent"]),
            offset_seconds=offset,
            report_delay_seconds=float(cfg.detector["max_event_seconds"]) + 2.0,
            quick_lock=str(s.get("quick_lock", "shabbat")),
            quick_lock_min_similarity=float(s.get("quick_lock_min_similarity", 0.95)),
            quick_lock_min_seconds=float(s.get("quick_lock_min_seconds", 5.0)),
            phase_accept_seconds=float(s.get("phase_accept_seconds", 3.0)),
            phase_accept_duration_tolerance=float(s.get("phase_accept_duration_tolerance", 0.25)),
        )


class OffHours:
    """Local-time ranges (`sync.expected_off`) when the elevator is expected to be stopped."""

    def __init__(self, ranges: list[dict], tz: str) -> None:
        self.tz = ZoneInfo(tz)
        self.ranges = [(self._minutes(r["from"]), self._minutes(r["to"])) for r in ranges]

    @staticmethod
    def _minutes(hhmm: str) -> int:
        h, m = str(hhmm).split(":")
        return int(h) * 60 + int(m)

    @classmethod
    def from_config(cls, cfg) -> OffHours:
        return cls(cfg.sync["expected_off"], cfg.calendar["timezone"])

    def active(self, now: float) -> bool:
        if not self.ranges:
            return False
        t = datetime.fromtimestamp(now, self.tz)
        m = t.hour * 60 + t.minute
        return any(a <= m < b if a <= b else (m >= a or m < b) for a, b in self.ranges)


class SyncEngine:
    def __init__(self, params: SyncParams, on_event: Callable[[dict], None] | None = None) -> None:
        self.p = params
        self.on_event = on_event
        self.cycle = params.cycle_seconds
        self.locked = False
        self.confirmed = True  # False after a quick lock, until the next stop is heard
        self._before_quick: tuple | None = None  # (last_anchor, last_sync_at, source) to undo it
        self.paused = False
        self.paused_since: float | None = None
        self.last_anchor: float | None = None
        self.last_sync_at: float | None = None
        self.locked_since: float | None = None
        self.source: str | None = None
        self.missed = 0
        self.n_next = 1
        self.pending: deque[_Pending] = deque(maxlen=20)
        self.in_window: bool | None = None
        self.expected_off = False
        self.state = "searching"
        self.cycle_history: deque[tuple[float, float]] = deque(maxlen=50)
        self.recent: deque[dict] = deque(maxlen=20)
        self.syncs_total = 0
        self._stream_gap = False
        self._now = 0.0
        # faint sounds: was the room quiet enough to hear a stop at t? (None: always)
        self.audible: Callable[[float], bool] | None = None
        self.unheard = 0  # expected stops in a row that a loud room drowned out
        self._slot: tuple | None = None  # (expected, error, cycle before, previous anchor, k)
        # what this elevator's anchor sounds like (mean excess spectrum), learned from syncs
        self.ref_spectrum = None
        self._ref_vetoes = 0  # pairs that matched each other but not the reference sound
        self.ref_duration: float | None = None  # how long the anchor sound usually lasts (seconds)
        self._lowsim_streak = 0  # accepted on phase in a row although the sound differed from the reference
        self._pair_sim: float | None = None  # best similarity between the candidate and a pending one

    # ---------------------------------------------------------------- helpers
    def _emit(self, kind: str, at: float, **data) -> None:
        ev = {"type": kind, "at": at} | data
        if self.on_event:
            self.on_event(ev)

    def _set_state(self, now: float) -> None:
        if self.locked:
            st = "locked"
        elif self.in_window is False and not self.paused:
            st = "idle"  # candidates are still collected and may lock
        elif self.pending:
            st = "provisional"
        elif self.paused:
            st = "paused"
        else:
            st = "searching"
        if st != self.state:
            old = self.state
            self.state = st
            self._emit("transition", now, **{"from": old, "to": st})

    def _clamp(self, c: float) -> float:
        base = self.p.cycle_seconds
        d = base * self.p.max_deviation_percent / 100.0
        return min(max(c, base - d), base + d)

    def _adapt(self, interval: float, k: int) -> None:
        if not self.p.adaptive or k < 1 or k > 3:
            return
        self.cycle = self._clamp(0.8 * self.cycle + 0.2 * (interval / k))
        self.cycle_history.append((self._now, self.cycle))

    def _lock(self, anchor: float, now: float, source: str, kind: str, **extra) -> None:
        was_locked = self.locked
        self.locked = True
        self.confirmed = True
        self._before_quick = None
        self.paused = False
        self.paused_since = None
        self.last_anchor = anchor
        self.last_sync_at = anchor
        self.locked_since = now if not was_locked or kind != "sync" else self.locked_since
        self.missed = 0
        self.unheard = 0
        self.n_next = 1
        self.source = source
        self.syncs_total += 1
        if kind != "sync":
            self.pending.clear()
        self._stream_gap = False
        if kind != "sync":
            self._slot = None
        self._emit(kind, now, anchor_time=anchor, cycle_seconds=round(self.cycle, 3), source=source, **extra)

    def _confirm(self, t: float, cand: Candidate) -> tuple[float, int] | None:
        """Return (older pending onset, k) if the candidate confirms a pending one: about
        k cycles later (k <= confirm_window_cycles), similar duration and similar sound."""
        best = None
        for pend in self.pending:
            p = pend.t
            d = t - p
            if d <= 0:
                continue
            k = round(d / self.cycle)
            if not 1 <= k <= self.p.confirm_window_cycles:
                continue
            tol = self.p.confirm_tolerance_seconds + 1.0 * (k - 1)
            err = abs(d - k * self.cycle)
            if err > tol:
                continue
            ratio = max(cand.duration, pend.duration) / max(1e-3, min(cand.duration, pend.duration))
            if ratio > self.p.confirm_max_duration_ratio:
                continue
            sim = similarity(cand.spectrum, pend.spectrum)
            if sim is not None and (self._pair_sim is None or sim > self._pair_sim):
                self._pair_sim = sim
            # right on the beat, both as long as an elevator sound: no need to also sound alike
            relaxed = (
                self.p.phase_accept_seconds > 0 and err <= self.p.phase_accept_seconds
                and min(cand.duration, pend.duration) >= self.p.quick_lock_min_seconds
                and ratio <= 1 + self.p.phase_accept_duration_tolerance
            )
            if sim is not None and sim < self.p.confirm_min_similarity and not relaxed:
                continue
            if self.ref_spectrum is not None and self._ref_vetoes < 3 and not relaxed:
                s1 = similarity(cand.spectrum, self.ref_spectrum)
                s2 = similarity(pend.spectrum, self.ref_spectrum)
                if (s1 is not None and s1 < self.p.confirm_min_similarity) or (
                        s2 is not None and s2 < self.p.confirm_min_similarity):
                    # after three such pairs the reference is probably outdated: allow it
                    self._ref_vetoes += 1
                    continue
            if best is None or err < best[2]:
                best = (p, k, err)
        return (best[0], best[1]) if best else None

    # ---------------------------------------------------------------- inputs
    def candidate(self, cand: Candidate, now: float) -> str:
        """Process a detector candidate. Returns the verdict."""
        self._now = now
        if cand.rejected:
            verdict = f"rejected_{cand.rejected}"
            cand.verdict = verdict
            self.recent.append(cand.as_dict())
            return verdict
        t = cand.onset - self.p.offset_seconds
        verdict = "unmatched"
        via = None
        phase_err = None  # seconds from the nearest expected stop, while locked
        self._pair_sim = None
        cand.ref_sim = similarity(cand.spectrum, self.ref_spectrum)
        if self.locked and self.last_anchor is not None:
            rel = t - self.last_anchor
            k = round(rel / self.cycle)
            if k >= 1:
                phase_err = rel - k * self.cycle
            slot = self._slot
            if (slot and self.source == "audio" and abs(t - slot[0]) < slot[1]
                    and abs(t - slot[0]) <= self.p.gate_seconds and not self._dissimilar(cand)):
                # a later sound in the same slot fits the expected phase better (e.g. a
                # door slam just before the elevator): replace that sync
                expected, _err, cycle_before, prev_anchor, k0 = slot
                replaced = self.last_anchor
                self.cycle = cycle_before
                self._adapt(t - prev_anchor, k0)
                self.syncs_total -= 1
                self._lock(t, now, "audio", "sync", replaces=replaced, error_s=round(t - expected, 2))
                self._slot = (expected, abs(t - expected), cycle_before, prev_anchor, k0)
                verdict = "sync"
            elif (k >= 1 and abs(rel - k * self.cycle) <= self.p.gate_seconds
                  and (not self._dissimilar(cand) or self._usual_on_phase(cand, abs(rel - k * self.cycle)))):
                expected = self.last_anchor + k * self.cycle
                slot = (expected, abs(t - expected), self.cycle, self.last_anchor, k)
                if self._dissimilar(cand):
                    via = "phase"  # right on time and as long as always, but it did not sound like it
                self._adapt(rel, k)
                self._lock(t, now, "audio", "sync", error_s=round(t - expected, 2), **({"via": via} if via else {}))
                self._slot = slot
                verdict = "sync"
            elif k == 0 and abs(rel) <= self.p.gate_seconds:
                verdict = "duplicate"
            else:
                # off-phase while locked: remember it; if the expected anchors are being
                # missed and two off-phase candidates confirm each other, re-phase.
                conf = self._confirm(t, cand)
                if conf and self.missed >= 1:
                    older, k2 = conf
                    self._adapt(t - older, k2)
                    self._lock(t, now, "audio", "rephase")
                    verdict = "rephase"
                else:
                    self.pending.append(_Pending(t, cand.duration, cand.spectrum))
                    verdict = "unmatched"
        else:
            conf = self._confirm(t, cand)
            if conf:
                older, k2 = conf
                self._adapt(t - older, k2)
                self._lock(t, now, "audio", "lock")
                verdict = "lock"
            elif self._quick_ok(cand):
                before = (self.last_anchor, self.last_sync_at, self.source)
                self._lock(t, now, "audio", "lock", confirmed=False)
                self.confirmed = False
                self._before_quick = before
                # keep it pending too, so a later pair can still lock if this one is dropped
                self.pending.append(_Pending(t, cand.duration, cand.spectrum))
                verdict = "quick_lock"
            else:
                self.pending.append(_Pending(t, cand.duration, cand.spectrum))
                verdict = "pending"
        if verdict in ("sync", "lock", "rephase"):
            self._learn_from(cand, via)
        cand.verdict = verdict
        self.recent.append(cand.as_dict())
        extra = {} if cand.ref_sim is None else {"ref_sim": round(cand.ref_sim, 3)}
        if self._pair_sim is not None:
            extra["pair_sim"] = round(self._pair_sim, 3)
        if via:
            extra["via"] = via
        if phase_err is not None:
            extra["phase_error_s"] = round(phase_err, 2)
        self._emit("candidate", now, onset=cand.onset, duration=round(cand.duration, 2),
                   peak_db=round(cand.peak_db, 1), verdict=verdict, **extra)
        self._prune(now)
        self._set_state(now)
        return verdict

    def _quick_ok(self, cand: Candidate) -> bool:
        """A single candidate may lock: it sounds like the learned anchor and is as long as one."""
        mode = self.p.quick_lock
        if mode == "off" or (mode != "always" and self.in_window is not True):
            return False
        if cand.duration < self.p.quick_lock_min_seconds or self.ref_spectrum is None:
            return False
        sim = similarity(cand.spectrum, self.ref_spectrum)
        return sim is not None and sim >= self.p.quick_lock_min_similarity

    def rounds(self, found: dict, now: float) -> str | None:
        """A faint sound found by laying the last rounds on top of each other (`RoundTracker`):
        `onset` is its time in the last round it was heard in. It locks, keeps a lock alive, or
        moves it when the expected stops are not heard."""
        self._now = now
        t = found["onset"] - self.p.offset_seconds
        info = {"via": "rounds", "heard": found["heard"], "of": found["rounds"]}
        verdict = None
        if not self.locked or self.last_anchor is None:
            self._lock(t, now, "audio", "lock", **info)
            verdict = "lock"
        else:
            rel = t - self.last_anchor
            k = round(rel / self.cycle)
            err = rel - k * self.cycle
            if abs(err) <= self.p.gate_seconds:
                if k >= 1:
                    self._lock(t, now, "audio", "sync", error_s=round(err, 2), **info)
                    self._slot = None
                    verdict = "sync"
            elif self.missed >= 2:
                self._lock(t, now, "audio", "rephase", **info)
                verdict = "rephase"
        self._set_state(now)
        return verdict

    def manual_sync(self, anchor_time: float, now: float) -> None:
        self._now = now
        self._lock(anchor_time, now, "manual", "lock")
        self._set_state(now)

    def tick(self, now: float, stream_ok: bool = True, in_window: bool | None = None,
             expected_off: bool = False) -> None:
        self._now = now
        self.in_window = in_window
        self.expected_off = expected_off
        if not stream_ok:
            self._stream_gap = True
        if self.locked and self.last_anchor is not None:
            while now > self.expected_next() + self.p.gate_seconds + self.p.report_delay_seconds:
                exp = self.expected_next()
                self.n_next += 1
                if self.audible is not None and self.confirmed and not self.audible(exp):
                    self.unheard += 1  # says nothing about the elevator; `stale` still limits it
                elif not self._stream_gap:
                    self.missed += 1
                    self._emit("miss", now, expected=exp, missed=self.missed)
                if not self.confirmed and self.missed >= 1:
                    # an unconfirmed quick lock whose next stop didn't come: it was not the elevator
                    self.locked = False
                    self.confirmed = True
                    if self._before_quick:
                        self.last_anchor, self.last_sync_at, self.source = self._before_quick
                    self._before_quick = None
                    self.syncs_total -= 1
                    self.missed = 0
                    self._emit("unlock", now, reason="unconfirmed", expected=exp)
                    break
                self._stream_gap = not stream_ok
                if self._pause_if_due(now):
                    break
            else:
                # no new miss, but the elevator may have just become expected to be off
                self._pause_if_due(now)
        idle_due = (
            in_window is False
            and (self.last_sync_at is None or now - self.last_sync_at > 2 * self.cycle)
        )
        if idle_due and (self.locked or self.paused):
            self.locked = False
            self.paused = False
            self.paused_since = None
        self._prune(now)
        self._set_state(now)

    def pause_limit(self) -> int:
        return self.p.pause_after_missed_off if self.expected_off else self.p.pause_after_missed

    def _pause_if_due(self, now: float) -> bool:
        if not self.locked or self.missed < self.pause_limit():
            return False
        self.locked = False
        self.paused = True
        self.paused_since = now
        self.pending.clear()
        self._emit("pause", now, last_sync_at=self.last_sync_at, missed=self.missed,
                   expected_off=self.expected_off)
        return True

    @property
    def approximate(self) -> bool:
        """Locked, but the last several stops were not heard: the times are a guess."""
        w = self.p.warn_after_missed
        return self.locked and w > 0 and self.missed + self.unheard >= w

    def _usual_on_phase(self, cand: Candidate, err: float) -> bool:
        """On the expected beat (within `phase_accept_seconds`) and as long as the anchor sound
        usually is: strong enough evidence without also asking it to sound the same."""
        p = self.p
        if p.phase_accept_seconds <= 0 or self.ref_duration is None or err > p.phase_accept_seconds:
            return False
        return abs(cand.duration - self.ref_duration) <= p.phase_accept_duration_tolerance * self.ref_duration

    def _learn_from(self, cand: Candidate, via: str | None) -> None:
        """Update what the anchor sound is like (spectrum and length) from an accepted stop."""
        d = float(cand.duration)
        self.ref_duration = d if self.ref_duration is None else 0.8 * self.ref_duration + 0.2 * d
        if cand.spectrum is None:
            return
        if via != "phase":
            self._lowsim_streak = 0
            self._learn(cand.spectrum)
            return
        # accepted on timing alone: keep the reference, unless this keeps happening (the sound
        # in the building has changed), then take the new one
        self._lowsim_streak += 1
        if self._lowsim_streak >= 3:
            self.ref_spectrum = np.array(cand.spectrum, dtype=np.float32)
            self._lowsim_streak = 0
            self._ref_vetoes = 0

    def _dissimilar(self, cand: Candidate) -> bool:
        if self.ref_spectrum is None or cand.spectrum is None:
            return False
        sim = similarity(cand.spectrum, self.ref_spectrum)
        return sim is not None and sim < self.p.sync_min_similarity

    def _learn(self, spectrum) -> None:
        spec = np.asarray(spectrum, dtype=np.float32)
        self._ref_vetoes = 0
        if self.ref_spectrum is None or len(self.ref_spectrum) != len(spec) or (
                similarity(spec, self.ref_spectrum) or 0) < self.p.confirm_min_similarity:
            self.ref_spectrum = spec.copy()
        else:
            self.ref_spectrum = 0.8 * self.ref_spectrum + 0.2 * spec

    def _prune(self, now: float) -> None:
        horizon = self.p.confirm_window_cycles * self.cycle + self.p.gate_seconds + self.p.report_delay_seconds
        while self.pending and now - self.pending[0].t > horizon:
            self.pending.popleft()

    # ---------------------------------------------------------------- outputs
    def expected_next(self) -> float:
        assert self.last_anchor is not None
        return self.last_anchor + self.n_next * self.cycle

    def is_stale(self, now: float) -> bool:
        return self.last_sync_at is None or now - self.last_sync_at > self.p.stale_after_seconds

    def prediction_status(self, now: float) -> tuple[bool, str | None]:
        if self.state == "locked":
            if self.is_stale(now):
                return False, "stale"
            return True, None
        return False, {
            "paused": "elevator_paused",
            "idle": "outside_shabbat",
        }.get(self.state, "no_sync")

    def snapshot(self) -> dict:
        return {
            "state": self.state,
            "locked": self.locked,
            "confirmed": self.confirmed,
            "paused": self.paused,
            "paused_since": self.paused_since,
            "last_anchor": self.last_anchor,
            "last_sync_at": self.last_sync_at,
            "locked_since": self.locked_since,
            "source": self.source,
            "missed": self.missed,
            "n_next": self.n_next,
            "cycle": self.cycle,
            "syncs_total": self.syncs_total,
            "ref_spectrum": [round(float(x), 2) for x in self.ref_spectrum]
            if self.ref_spectrum is not None else None,
            "ref_duration": None if self.ref_duration is None else round(self.ref_duration, 2),
        }

    def restore(self, snap: dict, now: float) -> None:
        """Restore after a restart. Expected anchors that passed while down are skipped
        without counting as misses. A snapshot from the future (the clock moved back, or a
        sped-up dev clock) is ignored apart from the cycle and the reference sound."""
        try:
            times = [snap.get(k) for k in ("last_anchor", "last_sync_at", "locked_since", "paused_since")]
            if any(t is not None and float(t) > now + 60 for t in times):
                snap = {"cycle": snap.get("cycle"), "ref_spectrum": snap.get("ref_spectrum"),
                        "ref_duration": snap.get("ref_duration")}
            self.cycle = self._clamp(float(snap.get("cycle") or self.cycle))
            self.last_anchor = snap.get("last_anchor")
            self.last_sync_at = snap.get("last_sync_at")
            self.source = snap.get("source")
            self.syncs_total = int(snap.get("syncs_total") or 0)
            if snap.get("ref_spectrum"):
                self._learn(snap["ref_spectrum"])
            if snap.get("ref_duration"):
                self.ref_duration = float(snap["ref_duration"])
            if snap.get("locked") and self.last_anchor is not None and not self.is_stale(now):
                self.locked = True
                self.confirmed = bool(snap.get("confirmed", True))
                self.locked_since = snap.get("locked_since")
                self.missed = int(snap.get("missed") or 0)
                late = now - self.last_anchor - self.p.gate_seconds - self.p.report_delay_seconds
                n = max(1, int(late // self.cycle) + 1)
                self.n_next = max(int(snap.get("n_next") or 1), n)
            elif snap.get("paused"):
                self.paused = True
                self.paused_since = snap.get("paused_since")
        except (TypeError, ValueError):
            return
        self._set_state(now)
