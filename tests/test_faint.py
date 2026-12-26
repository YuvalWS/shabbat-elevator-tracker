"""A buzz too faint for any single one to stand out, found and followed by its repetition."""

import numpy as np
import pytest

from shabbat_elevator_tracker import faint
from shabbat_elevator_tracker.calibrate import Features, calibrate_any
from shabbat_elevator_tracker.config import DEFAULTS, ConfigError, config_from_dict
from shabbat_elevator_tracker.embedded import (
    FeatureBuffer,
    check_learned,
    confirmed,
    learned_overrides,
)
from shabbat_elevator_tracker.sync import SyncEngine, SyncParams

T0 = 1_800_000_000.0


def home(hours, cycle=None, db=9.0, band=21, seconds=5.0, seed=1, second=None, noisy=False, beeps=False):
    """Band levels (0.1 s, 40 bands) of a room with random sounds, and a buzz every cycle."""
    r = np.random.default_rng(seed)
    n = int(hours * 36000)
    t = T0 + np.arange(n) * 0.1
    x = np.abs(r.normal(0, 3, (n, 40))).astype(np.float32)
    for _ in range(int(hours * (250 if noisy else 60))):  # voices, doors: many bands at once
        i, k = r.integers(0, n), r.integers(5, 60)
        lo = r.integers(0, 15)
        x[i:i + k, lo:lo + r.integers(12, 25)] += r.uniform(5, 25)
    if cycle:
        for part, level in ((0.0, db), (second, db * 0.6)):
            if part is None:
                continue
            for s in np.arange(40 + part * cycle, n / 10 - seconds, cycle):
                idx = np.arange(int(s * 10), int((s + seconds) * 10))
                if beeps:
                    idx = idx[(idx % 13) < 4]
                x[idx, band] += level
    return t, np.clip(x, 0, 40)


def test_a_faint_buzz_is_found_by_its_repetition():
    t, x = home(1.5, 404.4)
    f, _ = faint.find_cycle(t, x)
    assert f is not None and f.period == pytest.approx(404.4, abs=1) and f.band == 21
    rep = calibrate_any(Features(16000, t, x, []), config_from_dict({}), fit=False, lag_min=90)
    assert rep["method"] == "faint" and rep["cycle_seconds"] == pytest.approx(404.4, abs=1)


def test_beeps_are_found():
    t, x = home(1.5, 300, db=16, beeps=True)
    f, _ = faint.find_cycle(t, x)
    assert f is not None and f.period == pytest.approx(300, abs=1)


def test_a_second_floor_does_not_halve_the_cycle():
    t, x = home(2, 404.4, second=0.5)
    f, _ = faint.find_cycle(t, x)
    assert f is None or f.period == pytest.approx(404.4, abs=1)


@pytest.mark.parametrize("seed", range(4))
def test_nothing_is_found_where_nothing_repeats(seed):
    t, x = home(2, noisy=seed % 2 == 0, seed=seed)
    assert faint.find_cycle(t, x)[0] is None


def test_a_chirp_every_ten_seconds_is_not_an_elevator():
    t, x = home(1.5, 10, seconds=1.0)
    assert faint.find_cycle(t, x)[0] is None


def test_the_last_rounds_together_place_the_buzz():
    t, x = home(1.5, 404.4)
    f, _ = faint.find_cycle(t, x)
    d = faint.tune(t, x, f)
    bands = np.arange(d["band_hz"][0] // 100, d["band_hz"][1] // 100)
    live = faint.LiveScore(bands, d["smooth_seconds"], d["minus_room"], d["beeps"])
    rounds = faint.RoundTracker(d["smooth_seconds"])
    for i in range(0, len(t), 50):
        score, _ = live.push(x[i:i + 50])
        rounds.push(t[i:i + 50] - live.delay, score)
    found = rounds.locate(f.period)
    assert found and found["heard"] >= 5
    off = (found["onset"] - (T0 + 40) + 202) % 404.4 - 202
    assert abs(off) < 4


def engine():
    return SyncEngine(SyncParams.from_config(config_from_dict({"elevator": {"cycle_seconds": 400}})))


def test_rounds_lock_and_move_the_lock_only_when_stops_are_missed():
    s = engine()
    off = s.p.offset_seconds
    assert s.rounds({"onset": T0 + off, "heard": 7, "rounds": 8}, T0 + 10) == "lock"
    assert s.rounds({"onset": T0 + 402 + off, "heard": 7, "rounds": 8}, T0 + 410) == "sync"
    assert s.rounds({"onset": T0 + 900 + off, "heard": 7, "rounds": 8}, T0 + 910) is None
    s.missed = 2
    assert s.rounds({"onset": T0 + 900 + off, "heard": 7, "rounds": 8}, T0 + 910) == "rephase"


def test_a_stop_drowned_by_the_room_is_not_a_miss():
    s = engine()
    s.audible = lambda t: False
    s.rounds({"onset": T0 + s.p.offset_seconds, "heard": 7, "rounds": 8}, T0 + 10)
    s.confirmed = True
    s.tick(T0 + 4 * 400 + 60, True, True)
    assert s.locked and s.missed == 0 and s.unheard >= 3 and s.approximate


def test_a_weak_result_waits_for_a_second_one():
    weak = {"method": "faint", "sure": False, "cycle_seconds": 404.4}
    ok, maybe, _ = confirmed(weak, None)
    assert not ok and maybe == 404.4
    assert confirmed({**weak, "cycle_seconds": 404.9}, maybe)[0]
    assert not confirmed({**weak, "cycle_seconds": 380.0}, maybe)[0]
    assert confirmed({**weak, "sure": True}, None)[0]


def test_what_was_learned_can_be_imported_again():
    import json

    t, x = home(1.5, 404.4)
    c = learned_overrides(calibrate_any(Features(16000, t, x, []), config_from_dict({}), fit=False, lag_min=90))
    assert c["detector"]["smooth_seconds"] > 0
    assert check_learned(json.dumps({"config": c}))["config"] == c


def test_the_buffer_keeps_only_its_hours():
    b = FeatureBuffer(16000, 3600)
    for i in range(0, 3 * 36000, 600):
        b.add(T0 + np.arange(i, i + 600) * 0.1, np.zeros((600, 80), np.float32))
        if i % 18000 == 0:
            f = b.features()
    f = b.features()
    assert f.times[-1] - f.times[0] <= 3601


def test_smoothing_is_checked():
    assert DEFAULTS["detector"]["smooth_seconds"] == 0
    with pytest.raises(ConfigError):
        config_from_dict({"detector": {"smooth_seconds": 60}})
