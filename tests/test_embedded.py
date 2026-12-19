"""The phone build (`embedded.Phone`): push audio, learn an unknown elevator, answer the API."""

import io
import json
import zipfile

import numpy as np
import pytest
import yaml

from shabbat_elevator_tracker import synth
from shabbat_elevator_tracker.cli import main as cli_main
from shabbat_elevator_tracker.clock import ManualClock
from shabbat_elevator_tracker.config import config_from_dict
from shabbat_elevator_tracker.embedded import (
    Phone,
    accept,
    check_config,
    config_form,
    form_config,
    import_file,
    knows_sound,
    parse_floors,
)

T0 = 1_800_000_000.0
SR = 8000

# A different building from the reference one: fewer floors, a faster cycle (under the
# 5 minutes `calibrate` searches by default) and a buzz far above the default detector band.
BUILDING = """
building:
  name: "Other building"
  floors: ["0", "1", "2", "3", "4", "5"]
elevator:
  route: ["0", "1", "2", "3", "4", "5", "4", "3", "2", "1"]
  cycle_seconds: 240
  dwell_overrides: {}
anchor:
  floor: "2"
  route_index: 2
calendar:
  enabled: false
"""
BUZZ = (2600.0, 3400.0)


def synth_building(duration, seed=5, extra=None, anchor_db=35.0):
    raw = {**yaml.safe_load(BUILDING), "audio": {"sample_rate": SR}}
    for k, v in (extra or {}).items():
        raw[k] = {**raw.get(k, {}), **v}
    cfg = config_from_dict(raw)
    pl = synth.plan(cfg, duration, seed=seed, distractors_per_hour=15, anchor_db=anchor_db)
    for ev in pl.events:
        if ev.kind == "anchor":
            ev.band = BUZZ
    return pl


def run(phone, clock, pl, seed=5, start=0.0, until=None, base=T0, fresh=False):
    """fresh: the first chunk starts a new audio session (a jump in time, as after a reload)."""
    for t, x in synth.render(pl, seed=seed):
        if t < start:
            continue
        if until is not None and t >= until:
            break
        clock.set(base + t + 1)
        phone.push(x.tobytes(), base + t, fresh)
        fresh = False
        phone.tick()


def anchors_heard(phone):
    evs = phone.store.all_events(30, phone.clock.now())
    return [e["anchor_time"] for e in evs if e["type"] in ("sync", "lock", "rephase")]


@pytest.mark.slow
def test_learns_an_unknown_buzz_then_tracks_it(tmp_path):
    pl = synth_building(1.7 * 3600)
    clock = ManualClock(T0)
    phone = Phone(BUILDING, str(tmp_path), SR, clock)
    assert phone.learning
    run(phone, clock, pl, until=1800)
    st = phone.state()
    assert st["prediction"]["valid"] is False and st["prediction"]["reason"] == "learning"
    assert st["phone"]["learning"] and st["phone"]["buffered_minutes"] > 25
    run(phone, clock, pl, start=1800)
    assert not phone.learning, phone.last_result
    lr = phone.learned
    assert lr["config"]["elevator"]["cycle_seconds"] == pytest.approx(pl.cycle, abs=1.0)
    lo, hi = lr["config"]["detector"]["band_hz"]
    assert lo < BUZZ[1] and hi > BUZZ[0] and lo >= 2000, "the learned band is the new buzz, not the default"
    assert json.loads((tmp_path / "learned.json").read_text())["config"] == lr["config"]
    # after learning it tracks: syncs on the true onsets, and a valid prediction
    truth = np.array(pl.anchors) + T0
    heard = anchors_heard(phone)
    assert len(heard) >= 3
    assert max(np.min(np.abs(truth - a)) for a in heard) < 1.5
    assert phone.state()["prediction"]["valid"]
    # a restart keeps what was learned
    again = Phone(BUILDING, str(tmp_path), SR, clock)
    assert not again.learning and again.cfg.detector["band_hz"] == [lo, hi]
    # every attempt left its full report
    reports = sorted((tmp_path / "learn").glob("*.json"))
    assert reports and json.loads(reports[-1].read_text())["accepted"]
    assert "Cycle:" in reports[-1].with_suffix(".txt").read_text()


@pytest.mark.slow
def test_tuning_data_turns_into_a_fixed_config(tmp_path):
    """Learn with the band features logged, export, then: the learned config skips learning,
    and `calibrate --features` on the export finds the same sound on a PC."""
    text = BUILDING + "phone:\n  feature_log: spectra\n"
    pl = synth_building(1.2 * 3600)
    clock = ManualClock(T0)
    phone = Phone(text, str(tmp_path / "phone"), SR, clock)
    run(phone, clock, pl)
    assert not phone.learning
    data = phone.export_bundle()
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    assert {"config.yaml", "info.json", "events.jsonl", "learned-config.yaml"} <= set(names)
    assert any(n.startswith("learn/") for n in names)
    segs = [n for n in names if n.startswith("features/")]
    assert len(segs) >= 7  # 10-minute segments over 1.2 h
    assert not any(n.endswith((".wav", ".pcm", ".raw")) for n in names)

    fixed = phone.learned_config_yaml()
    assert knows_sound(yaml.safe_load(fixed))
    other = Phone(fixed, str(tmp_path / "other"), SR, ManualClock(T0))
    assert not other.learning
    assert other.cfg.detector["band_hz"] == phone.cfg.detector["band_hz"]

    zp = tmp_path / "tuning.zip"
    zp.write_bytes(data)
    out = tmp_path / "calibration.yaml"
    assert cli_main(["calibrate", "--features", str(zp), "-o", str(out), "--no-fit", "-q"]) == 0
    sug = yaml.safe_load(out.read_text())
    assert sug["elevator"]["cycle_seconds"] == pytest.approx(pl.cycle, abs=1.0)
    lo, hi = sug["detector"]["band_hz"]
    assert lo < BUZZ[1] and hi > BUZZ[0] and lo >= 2000


def test_phone_section_is_checked(tmp_path):
    with pytest.raises(ValueError, match="unknown keys"):
        Phone(BUILDING + "phone:\n  featurelog: spectra\n", str(tmp_path), SR, ManualClock(T0))
    with pytest.raises(ValueError, match="feature_log"):
        Phone(BUILDING + "phone:\n  feature_log: wav\n", str(tmp_path), SR, ManualClock(T0))
    p = Phone(BUILDING + "phone:\n  feature_log: off\n", str(tmp_path), SR, ManualClock(T0))
    assert p.feature_log is None


def test_config_that_names_the_sound_skips_learning(tmp_path):
    text = BUILDING + "detector:\n  band_hz: [2600, 3400]\n"
    pl = synth_building(1500)
    clock = ManualClock(T0)
    phone = Phone(text, str(tmp_path), SR, clock)
    assert not phone.learning
    run(phone, clock, pl)
    assert phone.state()["prediction"]["valid"]
    assert "phone" in phone.state() and phone.state()["phone"]["learning"] is False


def test_phone_settings_are_forced(tmp_path):
    text = BUILDING + "diagnostics:\n  clips: all\nserver:\n  allow_manual_sync: true\n"
    phone = Phone(text, str(tmp_path), SR, ManualClock(T0))
    assert phone.cfg.audio["source"] == "push"
    assert phone.cfg.diagnostics["clips"] == "off"  # never write audio on the phone
    assert phone.cfg.storage["save_clips"] is False
    assert phone.cfg.server["allow_manual_sync"] is False


def test_api_paths(tmp_path):
    phone = Phone(BUILDING, str(tmp_path), SR, ManualClock(T0))
    for path in ("/state", "/api/v1/health", "/events?limit=5", "/config/public", "/debug",
                 "/calendar?days=3", "/floors/3"):
        status, body = phone.get(path)
        assert status == 200, (path, body)
    assert phone.get("/floors/99")[0] == 404
    assert phone.get("/nope")[0] == 404
    assert phone.get("/events?limit=x")[0] == 400
    out = json.loads(phone.get_json("/events?limit=1"))
    assert out["status"] == 200 and len(out["body"]["events"]) == 1


def test_stream_lost_when_the_page_stops_feeding(tmp_path):
    clock = ManualClock(T0)
    phone = Phone(BUILDING, str(tmp_path), SR, clock)
    phone.push(np.zeros(SR, np.int16).tobytes(), T0 - 1)
    phone.tick()
    assert phone.state()["stream"]["state"] == "connected"
    clock.advance(30)
    phone.tick()
    assert phone.state()["stream"]["state"] == "lost"
    phone.push(np.zeros(SR, np.int16).tobytes(), clock.now() - 1)
    assert phone.state()["stream"]["state"] == "connected"


def test_relearn_forgets(tmp_path):
    (tmp_path / "learned.json").write_text(json.dumps(
        {"at": T0, "config": {"elevator": {"cycle_seconds": 250},
                              "detector": {"band_hz": [2600, 3400], "threshold_db": 22, "release_db": 12}}}))
    phone = Phone(BUILDING, str(tmp_path), SR, ManualClock(T0))
    assert not phone.learning and phone.cfg.elevator["cycle_seconds"] == 250
    phone.relearn()
    assert phone.learning and not (tmp_path / "learned.json").exists()
    assert phone.cfg.detector["band_hz"] == [600, 2200]


def test_accept_rules():
    good = {"anchor": {"count": 20, "self_similarity_min": 0.9}, "cycle_std": 0.4}
    assert accept(good)[0]
    assert not accept({"error": "no periodic activity found"})[0]
    assert not accept(good | {"cycle_std": 5.0})[0]
    assert not accept(good | {"anchor": {"count": 4, "self_similarity_min": 0.9}})[0]
    assert not accept(good | {"anchor": {"count": 20, "self_similarity_min": 0.5}})[0]


def test_random_sounds_lining_up_are_not_the_anchor():
    """A phone in a flat hears TV and talking: two unrelated sounds a cycle apart must not count
    as the elevator, a quieter stop heard in the same session is not the anchor, and another
    night (another phase) still counts."""
    from types import SimpleNamespace

    from shabbat_elevator_tracker.calibrate import _same_phase

    P = 404.4
    snd = lambda t, db=35.0: SimpleNamespace(onset=t, peak_db=db)  # noqa: E731
    buzz = [snd(100 + k * P) for k in range(9)]
    other_floor = [snd(250 + k * P, 22.0) for k in range(9)]
    pairs = [snd(330), snd(330 + P + 2), snd(1900), snd(1900 + 2 * P - 1)]  # phases far from both stops
    night2 = [snd(20000 + k * P) for k in range(5)]
    cands = buzz + other_floor + pairs + night2
    out = _same_phase(cands, np.ones(len(cands), bool), P)
    assert out.tolist() == [True] * 9 + [False] * 9 + [False] * 4 + [True] * 5


def test_a_reload_keeps_what_was_heard_while_learning(tmp_path):
    """With feature_log: spectra, a reload mid-learning takes the logged features back."""
    text = BUILDING + "phone:\n  feature_log: spectra\n"
    pl = synth_building(1500)
    clock = ManualClock(T0)
    phone = Phone(text, str(tmp_path), SR, clock)
    run(phone, clock, pl, until=1500)
    heard = phone.buffer.seconds
    phone.save()  # what the page does when it is hidden or closed
    again = Phone(text, str(tmp_path), SR, clock)
    assert again.learning and again.buffer.seconds == pytest.approx(heard, abs=1)
    plain = Phone(BUILDING, str(tmp_path / "plain"), SR, clock)
    assert plain.buffer.seconds == 0  # without the feature log nothing is kept on disk


LEARNED = {"at": T0 - 3600, "summary": {"cycle_seconds": 238.5, "sounds": 12},
           "config": {"elevator": {"cycle_seconds": 238.5},
                      "detector": {"band_hz": [2600, 3400], "threshold_db": 22, "release_db": 12}}}


def test_each_file_goes_out_and_back_in(tmp_path):
    """Export every file kind; put the learned sound and the config into another phone."""
    a = tmp_path / "a"
    assert import_file(str(a), "learned", json.dumps(LEARNED).encode(), SR)["config"] is None
    phone = Phone(BUILDING, str(a), SR, ManualClock(T0))
    assert not phone.learning and phone.cfg.elevator["cycle_seconds"] == 238.5
    assert json.loads(phone.export_file("learned"))["config"] == LEARNED["config"]
    assert knows_sound(yaml.safe_load(phone.export_file("learned_config")))
    assert b'"type": "start"' in phone.export_file("events")
    with pytest.raises(ValueError, match="unknown file kind"):
        phone.export_file("audio")

    b = tmp_path / "b"
    out = import_file(str(b), "config", phone.export_file("learned_config"), SR)
    assert "no learning" in out["message"]
    other = Phone(out["config"], str(b), SR, ManualClock(T0))
    assert not other.learning and other.cfg.detector["band_hz"] == [2600, 3400]

    fresh = Phone(BUILDING, str(tmp_path / "c"), SR, ManualClock(T0))
    assert fresh.export_file("learned") is None and fresh.export_file("learned_config") is None


@pytest.mark.parametrize("kind, data, why", [
    ("learned", b"not json", "bad JSON"),
    ("learned", json.dumps({"config": {"elevator": {"cycle_seconds": 240}}}).encode(), "band_hz"),
    ("learned", json.dumps({**LEARNED, "config": {**LEARNED["config"], "detector": {"band_hz": [2600, 6000]}}}).encode(),
     "does not fit"),
    ("learned", json.dumps({**LEARNED, "config": {**LEARNED["config"], "audio": {"source": "x"}}}).encode(), "unexpected"),
    ("config", b"building: [", "not valid YAML"),
    ("config", BUILDING.replace('floor: "2"', 'floor: "9"').encode(), "anchor.floor"),
    ("config", (BUILDING + "phone:\n  learn_min: 5\n").encode(), "unknown keys"),
    ("config", b"\xff\xfe\x00", "UTF-8"),
    ("backup", b"PK not really", "not a zip"),
])
def test_a_wrong_file_changes_nothing(tmp_path, kind, data, why):
    d = tmp_path / "phone"
    import_file(str(d), "learned", json.dumps(LEARNED).encode(), SR)
    before = sorted(p.name for p in d.iterdir())
    learned = (d / "learned.json").read_text()
    with pytest.raises(ValueError, match=why):
        import_file(str(d), kind, data, SR)
    assert sorted(p.name for p in d.iterdir()) == before
    assert (d / "learned.json").read_text() == learned


def test_a_backup_restores_the_phone(tmp_path):
    a = tmp_path / "a"
    import_file(str(a), "learned", json.dumps(LEARNED).encode(), SR)
    phone = Phone(BUILDING, str(a), SR, ManualClock(T0))
    (a / "learn").mkdir()
    (a / "learn" / "20270101-120000.json").write_text("{}")
    phone.save()
    backup = phone.export_file("backup")
    assert "learned.json" in zipfile.ZipFile(io.BytesIO(backup)).namelist()

    b = tmp_path / "b"
    (b).mkdir()
    (b / "state.json").write_text('{"phase": "old"}')  # from before: belongs to another sound
    out = import_file(str(b), "backup", backup, SR)
    assert out["config"] == BUILDING and "1 data files" in out["message"]
    assert not (b / "state.json").exists() and (b / "learn" / "20270101-120000.json").exists()
    restored = Phone(out["config"], str(b), SR, ManualClock(T0))
    assert not restored.learning and restored.cfg.elevator["cycle_seconds"] == 238.5

    # a backup of a phone that had learned nothing: the new phone learns too
    empty = Phone(BUILDING, str(tmp_path / "c"), SR, ManualClock(T0)).export_file("backup")
    import_file(str(b), "backup", empty, SR)
    assert not (b / "learned.json").exists()

    # an older backup (no learned.json): its learned-config.yaml carries the sound
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(backup)) as zin, \
            zipfile.ZipFile(buf, "w") as zout:
        for n in zin.namelist():
            if n != "learned.json":
                zout.writestr(n, zin.read(n))
    out = import_file(str(tmp_path / "d"), "backup", buf.getvalue(), SR)
    assert knows_sound(yaml.safe_load(out["config"]))

    # names outside learn/ and features/ are not written
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("config.yaml", BUILDING)
        z.writestr("../evil.txt", "x")
        z.writestr("features/../../evil.npz", "x")
    import_file(str(tmp_path / "e"), "backup", buf.getvalue(), SR)
    assert not list(tmp_path.glob("**/evil*"))


def test_check_config_lists_the_problems():
    assert check_config(BUILDING, SR)["anchor"]["floor"] == "2"
    with pytest.raises(ValueError, match="mapping"):
        check_config("- a list", SR)


@pytest.mark.slow
def test_a_quiet_buzz_is_learned(tmp_path):
    """A buzz heard through a closed door: 13 dB over the background in its band, too weak for
    the broadband cycle search and for the usual 25 dB anchor level."""
    pl = synth_building(1.4 * 3600, anchor_db=13.0)
    clock = ManualClock(T0)
    phone = Phone(BUILDING, str(tmp_path), SR, clock)
    run(phone, clock, pl)
    assert not phone.learning, phone.last_result
    rep = json.loads(sorted((tmp_path / "learn").glob("*.json"))[-1].read_text())["report"]
    assert rep["cycle_found_in"] == "loudest band" and rep["anchor_level_db"] < 25
    assert phone.learned["config"]["elevator"]["cycle_seconds"] == pytest.approx(pl.cycle, abs=1.0)
    lo, hi = phone.learned["config"]["detector"]["band_hz"]
    assert lo < BUZZ[1] and hi > BUZZ[0]
    truth = np.array(pl.anchors) + T0
    heard = anchors_heard(phone)
    assert len(heard) >= 2 and max(np.min(np.abs(truth - a)) for a in heard) < 1.5


WITH_CALENDAR = BUILDING.replace("enabled: false", "enabled: true")  # no place: Tel Aviv, +-30 min


def learned_loud(tmp_path, cycle):
    """What the phone learned next to the door: the buzz 30 dB over the background."""
    (tmp_path / "learned.json").write_text(json.dumps({"at": T0 - 86400, "config": {
        "elevator": {"cycle_seconds": cycle},
        "detector": {"band_hz": [2600, 3400], "threshold_db": 30, "release_db": 20}}}))


@pytest.mark.slow
@pytest.mark.parametrize("same_cycle", [True, False])
def test_a_moved_phone_learns_again_after_a_silent_hour(tmp_path, same_cycle):
    """Moved after learning: the buzz is now 16 dB over the background, under the learned level.
    After an hour of the Shabbat window with nothing heard the phone learns again, and takes the
    new level only when the cycle is the one it learned (the same elevator)."""
    pl = synth_building(1.5 * 3600, anchor_db=16.0)
    learned_loud(tmp_path, round(pl.cycle, 1) if same_cycle else 300.0)
    clock = ManualClock(T0)
    phone = Phone(WITH_CALENDAR, str(tmp_path), SR, clock)
    assert not phone.learning
    start = phone.svc.calendar.next_span(T0).window_start + 60
    run(phone, clock, pl, base=start, until=3500)
    assert phone.watching and phone.last_recheck is None
    run(phone, clock, pl, base=start, start=3500)
    rechecks = [e for e in phone.store.all_events(30, clock.now()) if e.get("recheck")]
    assert rechecks and rechecks[0]["accepted"] is same_cycle
    det = json.loads((tmp_path / "learned.json").read_text())["config"]["detector"]
    if same_cycle:
        assert det["threshold_db"] < 20 and phone.cfg.detector["threshold_db"] == det["threshold_db"]
        assert phone.state()["phone"]["learned"]["rechecked_at"]
        truth = np.array(pl.anchors) + start
        heard = anchors_heard(phone)
        assert len(heard) >= 2 and max(np.min(np.abs(truth - a)) for a in heard) < 1.5
    else:
        assert det["threshold_db"] == 30 and phone.cfg.detector["threshold_db"] == 30
        assert "not the learned 300" in rechecks[0]["why"]


def test_no_recheck_buffer_outside_the_window(tmp_path):
    """On a weekday the learned phone keeps no audio features for a re-check."""
    pl = synth_building(300)
    learned_loud(tmp_path, 240.0)
    clock = ManualClock(T0)
    phone = Phone(WITH_CALENDAR, str(tmp_path), SR, clock)
    run(phone, clock, pl)  # Friday morning: before the window
    assert not phone.watching and phone.buffer.frames == 0


FLOOR_ONLY = """
anchor:
  floor: "2"
elevator:
  cycle_seconds: 240
detector:
  band_hz: [2600, 3400]
"""


def test_floor_only_tracks_when_the_elevator_leaves(tmp_path):
    """No floors or route: the phone times its own floor; the buzz is just before the doors close."""
    pl = synth_building(1500)
    clock = ManualClock(T0)
    phone = Phone(FLOOR_ONLY, str(tmp_path), SR, clock)
    st = phone.state()
    assert st["layout"] == {"floors_known": False, "leave_buffer_seconds": 5.0}
    assert st["building"]["name"] == ""  # not the example building's name
    stop = st["timeline"]["stops"][0]
    assert stop["floor"] == "2" and stop["door_close"] - stop["arrive"] == pytest.approx(7.5)  # not stretched
    run(phone, clock, pl)
    assert phone.state()["prediction"]["valid"]
    truth = np.array(pl.anchors) + T0
    heard = anchors_heard(phone)
    assert heard
    # the arrival is put 6.5 s before the buzz (doors close 7.5 s after arriving, the buzz 1 s before)
    assert max(np.min(np.abs(truth - 6.5 - a)) for a in heard) < 1.5


def test_no_place_uses_a_wide_window_and_shows_no_times(tmp_path):
    phone = Phone("anchor: {floor: '3'}\n", str(tmp_path), SR, ManualClock(T0))
    c = phone.cfg.calendar
    assert (c["latitude"], c["longitude"]) == (32.0853, 34.7818)  # Tel Aviv
    assert c["elevator_window"] == {"before_start_minutes": 30, "after_end_minutes": 30}
    assert phone.state()["calendar"]["location_set"] is False
    placed = Phone("calendar: {latitude: 31.778, longitude: 35.235}\n", str(tmp_path / "b"), SR, ManualClock(T0))
    assert placed.state()["calendar"]["location_set"] is True
    assert placed.cfg.calendar["elevator_window"]["before_start_minutes"] == 10  # the usual default


def test_parse_floors():
    assert parse_floors("0-3") == ["0", "1", "2", "3"]
    assert parse_floors("-1-1, G") == ["-1", "0", "1", "G"]
    assert parse_floors("3 2 1") == ["3", "2", "1"]


def test_the_form_writes_the_config_and_reads_it_back():
    text = form_config("", {"floor": "3"})
    assert yaml.safe_load(text) == {"anchor": {"floor": "3"}}
    check_config(text)
    f = {"floor": "3", "layout": True, "floors": "0-6", "route_kind": "updown", "dwell": "12",
         "place": "jerusalem", "latitude": 31.778, "longitude": 35.235, "elevation_m": 754, "candle": "40"}
    full = yaml.safe_load(form_config(text + "phone: {learn_min_minutes: 45}\n", f))
    assert full["elevator"]["route"] == ["0", "1", "2", "3", "4", "5", "6", "5", "4", "3", "2", "1"]
    assert full["anchor"] == {"floor": "3", "route_index": 3}  # it stops at 3 twice: the first visit
    assert full["calendar"]["candle_lighting_minutes"] == 40 and full["calendar"]["place"] == "jerusalem"
    assert full["phone"] == {"learn_min_minutes": 45}  # what the form does not show is kept
    back = config_form(yaml.safe_dump(full))
    assert back["layout"] and back["floors"] == "0-6" and back["route_kind"] == "updown"
    assert back["place"] == "jerusalem" and back["candle"] == 40 and back["dwell"] == 12
    # clearing the layout and the place goes back to the floor only
    plain = yaml.safe_load(form_config(yaml.safe_dump(full), {"floor": "3", "place": ""}))
    assert "building" not in plain and "route" not in plain.get("elevator", {})
    assert "latitude" not in plain.get("calendar", {})


def test_each_setup_screen_changes_only_its_own_part():
    text = form_config("", {"place": "jerusalem", "latitude": 31.778, "longitude": 35.235, "candle": 40})
    # the building wizard: lists from the page, its own stop order and a longer stop at the lobby
    f = {"layout": True, "floor": "4", "floors": ["G", "1", "2", "3", "4"], "route_kind": "custom",
         "route": ["G", "2", "4", "3", "1"], "dwell": 8, "stops": {"G": 30, "9": 40}}
    full = yaml.safe_load(form_config(text, f))
    assert full["calendar"]["place"] == "jerusalem"  # the city stays
    assert full["elevator"] == {"route": ["G", "2", "4", "3", "1"], "dwell_overrides": {"G": 30}, "dwell_seconds": 8}
    assert full["anchor"] == {"floor": "4"} and full["building"]["default_floor"] == "4"
    back = config_form(yaml.safe_dump(full))
    assert back["floor_list"] == ["G", "1", "2", "3", "4"] and back["route_list"] == ["G", "2", "4", "3", "1"]
    assert back["stops"] == {"G": 30}
    # the city screen leaves the building alone
    named = yaml.safe_load(form_config(yaml.safe_dump(full), {"name": "Home", "place": ""}))
    assert named["elevator"] == full["elevator"] and named["building"]["name"] == "Home"
    assert "latitude" not in named.get("calendar", {})


@pytest.mark.parametrize("form, why", [
    ({"layout": True, "floors": "0-6"}, "floor_needed"),
    ({"layout": True, "floors": "0-6", "floor": "9"}, "floor_not_in"),
    ({"layout": True, "floors": "0-6", "floor": "3", "route_kind": "custom", "route": "0, 2, 4, 6"}, "floor_not_on_route"),
    ({"dwell": "x"}, "not_number"),
    ({"place": "other", "latitude": "32"}, "coords"),
    ({"layout": True, "floors": ["0", "1", "1"], "floor": "1"}, "floors_twice"),
    ({"layout": True, "floors": "0-3", "floor": "1", "route_kind": "custom", "route": ["0", "1", "1", "3"]}, "route_repeat"),
    ({"layout": True, "floors": "0-3", "floor": "1", "route_kind": "custom", "route": ["0", "1", "7"]}, "route_unknown"),
    ({"layout": True, "floors": "0-3", "floor": "1", "route_kind": "custom", "route": ["1"]}, "route_few"),
    ({"layout": True, "floors": "0-3", "floor": "1", "stops": {"0": 900}}, "range"),
])
def test_the_form_refuses_what_cannot_run(form, why):
    with pytest.raises(ValueError, match=why):
        form_config("", form)


TEST_DATA = (WITH_CALENDAR.replace("enabled: true", "enabled: true\n  latitude: 31.77\n  longitude: 35.21")
             + "phone:\n  feature_log: shabbat\n")


def test_test_data_switch_writes_the_phone_section():
    on = form_config(BUILDING, {"test_data": True})
    assert yaml.safe_load(on)["phone"] == {"feature_log": "shabbat"}
    assert "Other building" in on  # the rest is kept
    off = form_config(on, {"test_data": False})
    assert "phone" not in yaml.safe_load(off)


def test_test_data_keeps_one_shabbat_and_stops_at_the_cap(tmp_path):
    """feature_log: shabbat keeps the band features of the elevator window only; the next
    Shabbat replaces them; at the size cap it stops. Its file has no name or coordinates."""
    pl = synth_building(300)
    clock = ManualClock(T0)
    phone = Phone(TEST_DATA, str(tmp_path), SR, clock)
    feats = tmp_path / "features"
    run(phone, clock, pl)  # Friday morning, before the window: nothing kept
    phone.save()
    assert not list(feats.glob("*.npz")) and phone.export_file("test_data") is None

    cal = phone.svc.calendar
    first = cal.next_span(T0)
    run(phone, clock, pl, base=first.window_start + 60, fresh=True)
    phone.save()
    kept = sorted(feats.glob("*.npz"))
    assert kept and phone.feature_log.span()["window_start"] == first.window_start
    td = phone.state()["phone"]["test_data"]
    assert td["segments"] == len(kept) and td["bytes"] > 0 and not td["full"]

    z = zipfile.ZipFile(io.BytesIO(phone.export_file("test_data")))
    names = z.namelist()
    assert any(n.startswith("features/") for n in names) and "events.jsonl" in names
    cfg = yaml.safe_load(z.read("config.yaml"))
    assert "latitude" not in cfg["calendar"] and "name" not in cfg["building"]
    assert json.loads(z.read("info.json"))["shabbat"]["window_start"] == first.window_start

    nxt = cal.next_span(first.window_end + 1)  # a week later: the old Shabbat goes
    run(phone, clock, pl, base=nxt.window_start + 60, until=120, fresh=True)
    phone.save()
    assert not set(kept) & set(feats.glob("*.npz")) and list(feats.glob("*.npz"))
    assert phone.feature_log.span()["window_start"] == nxt.window_start

    phone.feature_log.max_bytes = 1  # the cap: nothing more is kept once it is reached
    phone.save()
    assert phone.feature_log.full
    before = sorted(feats.glob("*.npz"))
    run(phone, clock, pl, base=nxt.window_start + 1000, until=120, fresh=True)
    phone.save()
    assert sorted(feats.glob("*.npz")) == before and phone.state()["phone"]["test_data"]["full"]
