import json
import logging

import pytest

from shabbat_elevator_tracker.admin import AdminAuth
from shabbat_elevator_tracker.config import config_from_dict
from shabbat_elevator_tracker.redact import LogRing, Scrubber, literals_from
from shabbat_elevator_tracker.report import CONFIG_KEYS, build_report
from shabbat_elevator_tracker.server import create_app

from .test_server import T0, make_service

TOKEN = "t" * 40
OTHER = "u" * 40


def auth(tok=TOKEN):
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
async def client(aiohttp_client, tmp_path, monkeypatch):
    monkeypatch.setenv("SET_ADMIN_TOKEN", TOKEN)
    svc, clock = make_service(tmp_path, expose_debug=False)
    svc.log_ring = LogRing(Scrubber(literals_from(svc.cfg)))
    cl = await aiohttp_client(create_app(svc))
    cl.svc, cl.clock = svc, clock
    return cl


async def test_wrong_or_missing_token_is_a_plain_404(client):
    for h in ({}, auth(OTHER), {"Authorization": "Basic " + TOKEN}, {"Authorization": "Bearer "}, auth("short")):
        r = await client.get("/api/v1/admin/report", headers=h)
        assert r.status == 404 and "report" not in (await r.text()).lower()


async def test_right_token_returns_the_report_without_caching_or_cors(client):
    r = await client.get("/api/v1/admin/report", headers=auth() | {"Origin": "https://example.org"})
    assert r.status == 200
    assert r.headers["Cache-Control"] == "no-store" and "Access-Control-Allow-Origin" not in r.headers
    rep = await r.json()
    assert rep["report_version"] == 1 and set(rep) >= {"now", "audio", "tracker", "calendar", "config_effective", "weeks", "disk", "logs"}


async def test_off_without_token_or_when_disabled(aiohttp_client, tmp_path, monkeypatch):
    monkeypatch.delenv("SET_ADMIN_TOKEN", raising=False)
    svc, _ = make_service(tmp_path)
    cl = await aiohttp_client(create_app(svc))
    assert (await cl.get("/api/v1/admin/report", headers=auth())).status == 404
    monkeypatch.setenv("SET_ADMIN_TOKEN", TOKEN)
    cfg = config_from_dict({"admin": {"enabled": False}})
    assert not AdminAuth(cfg).active


def test_rotation_accepts_either_token_and_short_ones_are_ignored():
    cfg = config_from_dict({})
    a = AdminAuth(cfg, {"SET_ADMIN_TOKEN": TOKEN, "SET_ADMIN_TOKEN_NEXT": OTHER})
    assert a.check(f"Bearer {TOKEN}") and a.check(f"Bearer {OTHER}") and not a.check("Bearer nope")
    assert not AdminAuth(cfg, {"SET_ADMIN_TOKEN": "tooshort"}).active


def feed(svc, events):
    for e in events:
        svc.store.add_event(e)


async def test_week_numbers_from_events(client):
    svc = client.svc
    now = T0 + 100  # inside the Shabbat window of 2026-11-07
    span = svc.calendar.current_span(now)
    ws = span.window_start
    feed(svc, [
        {"type": "start", "at": ws - 3600},
        {"type": "transition", "at": ws - 10, "from": "paused", "to": "searching"},
        {"type": "lock", "at": ws + 600, "anchor_time": ws + 590, "source": "audio"},
        {"type": "transition", "at": ws + 600, "from": "searching", "to": "locked"},
        {"type": "sync", "at": ws + 1000, "error_s": -1.0}, {"type": "sync", "at": ws + 1400, "error_s": 0.5, "via": "phase"},
        {"type": "miss", "at": ws + 1800, "expected": ws + 1790, "missed": 1},
        {"type": "slot", "at": ws + 1800, "outcome": "missed", "peak_score_db": 30.0},
        {"type": "miss", "at": ws + 2200, "expected": ws + 2190, "missed": 2},
        {"type": "slot", "at": ws + 2200, "outcome": "missed", "peak_score_db": 5.0},
        {"type": "candidate", "at": ws + 1790, "verdict": "unmatched", "phase_error_s": 2.0},
        {"type": "candidate", "at": ws + 1900, "verdict": "unmatched", "phase_error_s": 120.0},
        {"type": "pause", "at": ws + 2600, "expected_off": False, "missed": 6},
        {"type": "stream", "at": ws + 700, "state": "lost"}, {"type": "stream", "at": ws + 760, "state": "connected"},
    ])
    rep = build_report(svc, 1, now=ws + 3000)
    w = rep["weeks"][-1]
    assert w["minutes_to_first_lock"] == 10.0 and w["locks"] == 1 and w["syncs"] == 2 and w["syncs_by_phase_only"] == 1
    assert w["timing_error_s"]["max_abs"] == 1.0 and w["misses"] == 2 and w["misses_in_a_row_max"] == 2
    assert w["misses_with_a_loud_sound_nearby"] == 1 and w["on_phase_candidates_not_accepted"] == 1
    assert w["pauses_other"] == 1 and w["pauses_expected_off"] == 0
    assert w["stream_lost_times"] == 1 and w["stream_longest_gap_s"] == 60.0 and w["restarts"] == 0
    assert w["minutes_not_locked"] == 10.0  # locked from minute 10 on


async def test_report_contains_nothing_identifying(client, tmp_path):
    svc = client.svc
    logging.getLogger().addHandler(svc.log_ring)
    try:
        logging.getLogger("x").warning("stream error rtsp://user:pw@cam.example.org:8554/x at 10.1.2.3 in /var/lib/data")
    finally:
        logging.getLogger().removeHandler(svc.log_ring)
    svc.store.add_event({"type": "stream", "at": T0, "state": "lost", "error": "rtsp://user:pw@cam.example.org/x"})
    text = json.dumps(await (await client.get("/api/v1/admin/report", headers=auth())).json())
    for bad in ("rtsp", "cam.example", "10.1.2.3", "/var/lib", "secret", "user:pw", str(tmp_path), svc.store.instance_id, "Example building"):
        assert bad not in text, bad
    assert '"version"' not in text and "instance_id" not in text and "commit" not in text


def test_config_allow_list_has_no_secrets_or_locations():
    flat = {k for ks in CONFIG_KEYS.values() for k in ks} | set(CONFIG_KEYS)
    for bad in ("source", "auth", "name", "latitude", "longitude", "timezone", "data_dir", "login_url", "password"):
        assert bad not in flat


async def test_detail_lists_slots_candidates_and_clip_names(client, tmp_path):
    svc = client.svc
    ws = svc.calendar.current_span(T0 + 100).window_start
    feed(svc, [
        {"type": "slot", "at": ws + 900, "outcome": "missed", "expected": ws + 890, "missed": 1, "peak_score_db": 12.0,
         "peak_offset_s": 3.0, "seconds_above_release": 0.2, "background_db": -100.0, "threshold_db": 25.0,
         "near": [{"offset_s": 1.0, "duration": 6.5, "peak_db": 30.0, "ref_sim": 0.7, "verdict": "unmatched", "onset": 123.0}]},
        {"type": "candidate", "at": ws + 910, "duration": 6.5, "peak_db": 30.0, "verdict": "unmatched", "ref_sim": 0.7,
         "phase_error_s": 1.0},
        {"type": "sync", "at": ws + 1300, "error_s": 0.5},
    ])
    (tmp_path / "clips").mkdir()
    (tmp_path / "clips" / "20261107-131500-missed.wav").write_bytes(b"x")
    (tmp_path / "clips" / "notes.wav").write_bytes(b"x")
    rep = await (await client.get("/api/v1/admin/report?weeks=1&detail=1", headers=auth())).json()
    d = rep["detail_last_window"]
    assert d["missed_slots"][0]["near"][0]["ref_sim"] == 0.7 and "onset" not in d["missed_slots"][0]["near"][0]
    assert d["other_candidates"][0]["phase_error_s"] == 1.0 and d["sync_errors_s"][0][1] == 0.5
    assert d["clip_files"] == ["20261107-131500-missed.wav"]
    assert "detail_last_window" not in await (await client.get("/api/v1/admin/report", headers=auth())).json()
