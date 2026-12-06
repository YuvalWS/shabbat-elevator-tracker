import os
import time
import wave
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from shabbat_elevator_tracker.clock import ManualClock
from shabbat_elevator_tracker.config import ConfigError, config_from_dict
from shabbat_elevator_tracker.detector import Candidate
from shabbat_elevator_tracker.diagnostics import slot_report
from shabbat_elevator_tracker.service import Service
from shabbat_elevator_tracker.store import StateStore
from shabbat_elevator_tracker.sync import OffHours

from .test_server import SPEC, T0

TZ = ZoneInfo("Asia/Jerusalem")


def make(tmp_path, clips="all", **extra):
    cfg = config_from_dict({"storage": {"data_dir": str(tmp_path)}, "diagnostics": {"clips": clips, "clip_min_free_percent": 0},
                            "audio": {"source": "rtsp://user:secret@cam.local/x"}, **extra})
    clock = ManualClock(T0)
    svc = Service(cfg, clock=clock, store=StateStore(tmp_path))
    return svc, clock


def lock(svc, clock):
    C = svc.sync.cycle
    for k in range(2):
        clock.set(T0 + k * C + 10)
        svc.sync.candidate(Candidate(onset=T0 + k * C, duration=7, peak_db=35, mean_db=33, spectrum=SPEC),
                           clock.now())
    svc.ingest.status.state = "connected"
    svc.tick()
    assert svc.sync.locked
    return C


def feed_audio(svc, t0, t1):
    t = t0
    while t < t1:
        svc.diag.push_audio(t, np.zeros(16000, dtype=np.int16))
        t += 1.0


def tick_to(svc, clock, t):
    s = clock.now()
    while s < t:
        s += 2
        clock.set(s)
        svc.tick()


def events(svc, kind):
    return [e for e in svc.store.recent_events(2000) if e["type"] == kind]


# ---------------------------------------------------------------- slot_report
def test_slot_report_describes_the_window():
    hist = [(100 + i * 0.1, 3.0) for i in range(600)]
    hist[300] = (130.0, 18.5)  # the loudest thing near the expected time, below the threshold
    cands = [{"onset": 126.0, "duration": 1.2, "peak_db": 30.1, "similarity": 0.4, "rejected": "short",
              "verdict": "rejected_short"},
             {"onset": 400.0, "duration": 7, "peak_db": 35, "rejected": None, "verdict": "sync"}]
    r = slot_report(hist, cands, centre=128.0, gate=8.0, release_db=15, threshold_db=25, background_db=21.04)
    assert r["peak_score_db"] == 18.5 and r["peak_offset_s"] == 2.0
    assert r["seconds_above_release"] == 0.1
    assert r["background_db"] == 21.0
    assert [c["verdict"] for c in r["near"]] == ["rejected_short"] and r["near"][0]["offset_s"] == -2.0


def test_slot_report_without_audio_says_so():
    r = slot_report([], [], 50.0, 8.0, 15, 25, None)
    assert r["peak_score_db"] is None and r["near"] == []


# ---------------------------------------------------------------- service
def test_missed_stop_gets_a_slot_event_and_a_clip(tmp_path):
    svc, clock = make(tmp_path)
    C = lock(svc, clock)
    centre = T0 + 2 * C
    feed_audio(svc, centre - 30, centre + 45)
    svc.pipeline.score_hist.extend([(centre + 1.0, 12.0), (centre + 1.1, 19.0)])
    tick_to(svc, clock, centre + 60)
    slot = events(svc, "slot")[-1]
    assert slot["outcome"] == "missed" and slot["missed"] == 1
    assert slot["peak_score_db"] == 19.0 and slot["peak_offset_s"] == 1.1 and slot["threshold_db"] == 25.0
    name = f"{datetime.fromtimestamp(centre, TZ):%Y%m%d-%H%M%S}-missed.wav"
    clip = tmp_path / "clips" / name
    assert clip.exists()
    with wave.open(str(clip)) as w:
        assert 30 <= w.getnframes() / w.getframerate() <= 42  # about 40 s around the expected sound


def test_heard_stops_are_clipped_only_in_all_mode(tmp_path):
    for mode, expect in (("all", 1), ("misses", 0), ("off", 0)):
        d = tmp_path / mode
        svc, clock = make(d, clips=mode)
        C = lock(svc, clock)
        onset = T0 + 2 * C
        feed_audio(svc, onset - 12, onset + 20)
        clock.set(onset + 10)
        svc._on_candidate(Candidate(onset=onset, duration=7, peak_db=35, mean_db=33, spectrum=SPEC), "sync")
        assert len(list((d / "clips").glob("*-heard.wav"))) == expect, mode


def test_no_clips_outside_the_shabbat_window(tmp_path):
    svc, clock = make(tmp_path)
    assert svc.diag.wants("missed", True) and not svc.diag.wants("missed", False)
    assert svc.diag.wants("missed", None)  # calendar off: always


def test_old_clips_are_deleted_new_ones_kept(tmp_path):
    svc, _ = make(tmp_path)
    d = tmp_path / "clips"
    d.mkdir()
    old, new = d / "old.wav", d / "new.wav"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    eight_days = time.time() - 8 * 86400
    os.utime(old, (eight_days, eight_days))
    assert svc.diag.purge() == 1
    assert not old.exists() and new.exists()


def test_slot_log_can_be_turned_off(tmp_path):
    svc, clock = make(tmp_path, clips="off", diagnostics={"slot_log": False, "clips": "off"})
    C = lock(svc, clock)
    tick_to(svc, clock, T0 + 2 * C + 60)
    assert svc.sync.missed == 1 and events(svc, "slot") == []


def test_prediction_is_approximate_after_three_misses_then_paused_after_six(tmp_path):
    svc, clock = make(tmp_path, clips="off")
    C = lock(svc, clock)
    tick_to(svc, clock, T0 + C + 3 * C + 60)  # three stops in a row not heard
    p = svc.state()["prediction"]
    assert svc.sync.missed == 3 and p["valid"] is True and p["degraded"] == "approximate"
    tick_to(svc, clock, T0 + C + 6 * C + 60)
    p = svc.state()["prediction"]
    assert p["valid"] is False and p["reason"] == "elevator_paused"


def test_expected_off_hours_pause_after_the_first_miss(tmp_path):
    svc, clock = make(tmp_path, clips="off", sync={"expected_off": [{"from": "00:00", "to": "23:59"}]})
    C = lock(svc, clock)
    tick_to(svc, clock, T0 + 2 * C + 60)
    assert svc.sync.state == "paused"
    pause = events(svc, "pause")[-1]
    assert pause["missed"] == 1 and pause["expected_off"] is True


# ---------------------------------------------------------------- off hours and config
def local(h, m=0):
    return datetime(2026, 11, 28, h, m, tzinfo=TZ).timestamp()


def test_off_hours_ranges():
    o = OffHours([{"from": "03:00", "to": "06:00"}], "Asia/Jerusalem")
    assert o.active(local(3)) and o.active(local(5, 59)) and not o.active(local(6)) and not o.active(local(2, 59))
    wrap = OffHours([{"from": "22:00", "to": "02:00"}], "Asia/Jerusalem")
    assert wrap.active(local(23)) and wrap.active(local(1)) and not wrap.active(local(12))
    assert not OffHours([], "Asia/Jerusalem").active(local(4))


@pytest.mark.parametrize("sync", [
    {"warn_after_missed": 7},  # more than the pause threshold
    {"pause_after_missed": 0},
    {"pause_after_missed_off": 0},
    {"expected_off": [{"from": "3am", "to": "06:00"}]},
    {"expected_off": [{"from": 360, "to": "07:00"}]},  # an unquoted 6:00 in YAML is the number 360
    {"expected_off": "03:00-06:00"},
])
def test_bad_sync_thresholds_are_refused(sync):
    with pytest.raises(ConfigError):
        config_from_dict({"sync": sync})


def test_clips_off_written_as_yaml_boolean_means_off():
    assert config_from_dict({"diagnostics": {"clips": False}}).diagnostics["clips"] == "off"
    with pytest.raises(ConfigError):
        config_from_dict({"diagnostics": {"clips": "sometimes"}})


def _cfg(tmp_path, **dg):
    from shabbat_elevator_tracker.config import config_from_dict
    return config_from_dict({"storage": {"data_dir": str(tmp_path)}, "diagnostics": {"clips": "all", "clip_min_free_percent": 0, **dg}})


def test_size_cap_drops_heard_clips_first_then_oldest(tmp_path):
    import os

    from shabbat_elevator_tracker.diagnostics import Diagnostics
    d = Diagnostics(_cfg(tmp_path, clip_max_mb=0.003, clip_days=30), tmp_path, True)
    d.dir.mkdir()
    for i, name in enumerate(["a-heard", "b-missed", "c-heard", "d-missed"]):
        p = d.dir / f"2026010{i + 1}-000000-{name.split('-')[1]}.wav"
        p.write_bytes(b"x" * 1000)
        os.utime(p, (1_000_000 + i, 1_000_000 + i))
    assert d.purge(now=1_000_100) == 1  # 4 kB over a 3 kB cap: one clip goes
    left = sorted(p.name for p in d.dir.glob("*.wav"))
    assert "20260101-000000-heard.wav" not in left and len(left) == 3
    d.max_bytes = 1500
    d.purge(now=1_000_100)
    assert [p.name for p in d.dir.glob("*.wav")] == ["20260104-000000-missed.wav"]


def test_no_clips_when_the_disk_is_nearly_full(tmp_path):
    import numpy as np

    from shabbat_elevator_tracker.diagnostics import Diagnostics
    d = Diagnostics(_cfg(tmp_path, clip_min_free_percent=99.9), tmp_path, True)
    d.push_audio(0.0, np.zeros(16000 * 5, dtype=np.int16))
    assert d.save_slot("missed", 0.0, 4.0, 2.0) is None and not list(d.dir.glob("*.wav"))
    d.min_free = 0
    assert d.save_slot("missed", 0.0, 4.0, 2.0) is not None
