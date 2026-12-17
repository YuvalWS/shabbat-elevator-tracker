import pytest

from shabbat_elevator_tracker.config import (
    ConfigError,
    config_from_dict,
    expand_env_refs,
    load_config,
)


def test_example_config_loads(root):
    cfg = load_config(root / "config.example.yaml", env={})
    assert cfg.anchor["floor"] == "3"
    assert cfg.building["floors"][0] == "G"
    assert cfg.calendar["latitude"] == pytest.approx(32.0781)


def test_defaults_valid():
    cfg = config_from_dict({})
    assert cfg.elevator["cycle_seconds"] == 404.4


def test_floors_are_strings():
    cfg = config_from_dict({"building": {"floors": [-1, 0, 1, 2]}, "elevator": {"route": [0, 1, 2, -1],
                            "dwell_overrides": {}}, "anchor": {"floor": 1}})
    assert cfg.building["floors"] == ["-1", "0", "1", "2"]
    assert cfg.anchor["floor"] == "1"


@pytest.mark.parametrize(
    "patch, msg",
    [
        ({"elevator": {"route": ["G", "X"]}}, "unknown floors"),
        ({"elevator": {"route": ["G", "G", "2"]}}, "consecutive"),
        ({"anchor": {"floor": "99"}}, "anchor.floor"),
        ({"elevator": {"cycle_seconds": 30}}, "cycle_seconds"),
        ({"detector": {"release_db": 30}}, "release_db"),
        ({"detector": {"band_hz": [600, 9000]}}, "band_hz"),
        ({"elevator": {"door_transition_seconds": 6}}, "door_transition"),
        ({"audio": {"auth": {"type": "magic"}}}, "auth.type"),
        ({"audio": {"auth": {"type": "frigate"}}}, "login_url"),
        ({"server": {"dev_clock_speed": 10}, "audio": {"source": "rtsp://x/y"}}, "dev_clock_speed"),
        ({"calendar": {"timezone": "Mars/Base"}}, "timezone"),
    ],
)
def test_validation_errors(patch, msg):
    with pytest.raises(ConfigError, match=msg):
        config_from_dict(patch)


def test_duplicate_anchor_floor_needs_route_index():
    route = ["G", "3", "5", "3"]
    with pytest.raises(ConfigError, match="route_index"):
        config_from_dict({"elevator": {"route": route, "dwell_overrides": {}}})
    cfg = config_from_dict({"elevator": {"route": route, "dwell_overrides": {}}, "anchor": {"route_index": 3}})
    assert cfg.anchor["route_index"] == 3


def test_env_overrides():
    cfg = config_from_dict({}, env={"SET_AUDIO_SOURCE": "rtsp://a/b", "SET_PORT": "9000",
                                    "SET_CFG__sync__gate_seconds": "5", "SET_AUTH_TYPE": "basic"})
    assert cfg.audio["source"] == "rtsp://a/b"
    assert cfg.server["port"] == 9000
    assert cfg.sync["gate_seconds"] == 5
    assert cfg.audio["auth"]["type"] == "basic"


def test_building_name_per_language():
    cfg = config_from_dict({"building": {"name": {"en": "Oak 5", "fr": "Chene 5"}}})
    assert cfg.building["name"]["fr"] == "Chene 5"
    with pytest.raises(ConfigError, match="building.name"):
        config_from_dict({"building": {"name": {"en": 5}}})
    with pytest.raises(ConfigError, match="building.name"):
        config_from_dict({"building": {"name": 5}})
    assert config_from_dict({"building": {"name": ""}}).building["name"] == ""  # no name: the page's title


def test_env_clock_time_stays_string():
    cfg = config_from_dict({}, env={"SET_CFG__audio__loop_start": "00:56"})
    assert cfg.audio["loop_start"] == "00:56"


def test_dev_speed_allowed_for_loop():
    cfg = config_from_dict({"server": {"dev_clock_speed": 10}, "audio": {"source": "loop:somewhere"}})
    assert cfg.server["dev_clock_speed"] == 10


def test_expand_env_refs():
    assert expand_env_refs("rtsp://${U}:${P}@h/x", {"U": "me", "P": "pw"}) == "rtsp://me:pw@h/x"
    assert expand_env_refs("${MISSING}x", {}) == "x"


def test_public_config_hides_source_and_location():
    cfg = config_from_dict({"audio": {"source": "rtsp://user:pw@cam/x"}})
    pub = cfg.public()
    text = str(pub)
    assert "rtsp" not in text and "pw" not in text
    assert "latitude" not in pub["calendar"]


def test_quick_lock_values():
    from shabbat_elevator_tracker.config import ConfigError, load_config

    assert load_config(None).sync["quick_lock"] == "shabbat"
    assert load_config(None, env={"SET_CFG__sync__quick_lock": "off"}).sync["quick_lock"] == "off"
    assert load_config(None, env={"SET_CFG__sync__quick_lock": "always"}).sync["quick_lock"] == "always"
    with pytest.raises(ConfigError):
        load_config(None, env={"SET_CFG__sync__quick_lock": "sometimes"})


def test_buzz_lead_gives_the_arrival_offset():
    """The sound is the door-closing buzz: the arrival is (dwell - transition - lead) before it."""
    from shabbat_elevator_tracker.model import timeline_from_config
    from shabbat_elevator_tracker.sync import SyncParams

    assert SyncParams.from_config(config_from_dict({})).offset_seconds == 0.0  # not set: as before
    cfg = config_from_dict({"anchor": {"sound_before_doors_close_seconds": 1.0}})
    closes_at = timeline_from_config(cfg).stops[0].door_close  # ~ 10 - 2.5 s after the arrival
    assert closes_at == pytest.approx(7.5, abs=0.2)
    assert SyncParams.from_config(cfg).offset_seconds == pytest.approx(closes_at - 1.0)
    # it replaces offset_seconds
    both = config_from_dict({"anchor": {"sound_before_doors_close_seconds": 1.0, "offset_seconds": 3.0}})
    assert SyncParams.from_config(both).offset_seconds == pytest.approx(closes_at - 1.0)


@pytest.mark.parametrize("lead", [-0.1, 7.6, 30])
def test_buzz_lead_must_fit_before_the_doors_close(lead):
    with pytest.raises(ConfigError, match="sound_before_doors_close_seconds"):
        config_from_dict({"anchor": {"sound_before_doors_close_seconds": lead}})
