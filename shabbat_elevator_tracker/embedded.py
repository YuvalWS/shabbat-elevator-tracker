"""The tracker inside a phone page: Pyodide (CPython in WebAssembly) in a Web Worker.

The page's AudioWorklet timestamps 16-bit mono PCM and the worker hands it to `Phone.push()`;
`tick()` runs every second; `state_json()` and `get_json()` answer what the HTTP API answers
on the server, so the same web client renders it. Nothing here imports aiohttp or ffmpeg.

A new building's elevator sounds different, so the phone does not assume the reference
building's buzz: until it has learned the sound (or the config names `detector.band_hz`
itself) it predicts nothing, keeps the 0-4 kHz band features of the last hours, and runs
the `calibrate` analysis on them every half hour. When the result is clear (enough sounds
on a steady cycle that sound alike) it applies the cycle, band and threshold, saves them in
`learned.json`, and starts tracking with them.

For tuning without recordings: every learning attempt keeps its full `calibrate` report
(`learn/`), the learned values can be downloaded as a plain config, and with
`phone.feature_log: spectra` the 0-4 kHz band features themselves (levels per 100 Hz band,
ten per second, no audio) are kept for `calibrate --features` on a PC. Everything is in one
zip from `export_bundle()`.
"""

from __future__ import annotations

import copy
import datetime as dt
import io
import json
import logging
import re
import time
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import numpy as np
import yaml

from .calibrate import Features, calibrate_faint, calibrate_features, format_report
from .clock import Clock, RealClock
from .config import DEFAULTS, Config, _deep_merge, config_from_dict
from .features import BAND_HZ
from .service import Service
from .store import StateStore

log = logging.getLogger(__name__)

LEARN_MAX_HZ = 4000.0  # features kept for learning (calibrate looks for the buzz below 4 kHz)
LEARN_KEEP_SECONDS = 8 * 3600  # rolling window of features (about 3 MB per hour)
LEARNED_FILE = "learned.json"
LOUD_KEEP_SECONDS = 4 * 3600  # the search for loud buzzes looks at the last of it
REPORTS_KEPT = 20
FEATURE_SEGMENT_SECONDS = 600
FEATURE_SCALE = 4.0  # stored as uint8 quarter-dB steps (excess is clipped to 0..40 dB)
FEATURE_LOG_MAX_MB = 150.0  # feature_log: shabbat stops there (over 100 hours: Shabbat and a two-day festival)
SPAN_FILE = "span.json"  # feature_log: shabbat: the Shabbat (elevator window) the features are from

# The `phone:` section of the config (only the phone reads it).
PHONE_DEFAULTS = {
    "learn_min_minutes": 60,  # the analysis needs an hour of the elevator running
    "learn_every_minutes": 30,
    "min_cycle_seconds": 90,  # shortest cycle searched; a small building cycles faster than 5 min
    # off | shabbat | spectra: keep the band features (never audio) for `calibrate --features`.
    # shabbat (the "test data" switch): only inside the elevator window, kept until the next one
    # starts, at most FEATURE_LOG_MAX_MB. spectra: all the time, the last feature_log_hours.
    "feature_log": "off",
    "feature_log_hours": 36,
    # with no building layout the screen counts down to the moment the elevator leaves this
    # floor (the buzz is just before its doors close), this many seconds early
    "leave_buffer_seconds": 5,
}

# No building layout (floors and route): the phone still knows its own floor's rhythm. Inside it
# is a two-stop route: this floor and one stop that stands for the rest of the round.
HERE = "here"
REST = "~"
# No place: the Shabbat window comes from Tel Aviv's times, widened so it covers the rest of the
# country (Jerusalem lights candles earlier); no exact time is shown.
DEFAULT_PLACE = {"latitude": 32.0853, "longitude": 34.7818, "elevation_m": 10.0, "timezone": "Asia/Jerusalem",
                 "israel": True, "candle_lighting_minutes": 18, "havdalah_minutes": 0}
NO_PLACE_WINDOW_MINUTES = 30

# Accepting a learned sound without anyone checking: all of these must hold.
ACCEPT_MIN_ANCHORS = 10
ACCEPT_MAX_CYCLE_STD = 2.0
ACCEPT_MIN_SELF_SIMILARITY = 0.75

# The phone was moved after it learned: inside the elevator window, after this much audio with
# no buzz heard, learn again from that audio, and take the new sound only on the same cycle.
RECHECK_AFTER_SECONDS = 3600
RECHECK_CYCLE_TOLERANCE = 0.02  # of the cycle (and at least 3 s)


def _forced(data_dir: str, sample_rate: int) -> dict:
    """Settings the phone decides, whatever the config says."""
    return {
        "audio": {"source": "push", "sample_rate": int(sample_rate), "auth": {"type": "none"}},
        "storage": {"data_dir": data_dir, "save_clips": False},
        # no audio is ever written on the phone; the per-slot log stays (numbers only)
        "diagnostics": {"clips": "off"},
        "server": {"count_clients": False, "expose_debug": True, "allow_manual_sync": False,
                   "dev_clock_speed": 1.0},
        "admin": {"enabled": False},
    }


def parse_user_config(text: str) -> dict:
    try:
        raw = yaml.safe_load(text or "") or {}
    except yaml.YAMLError as e:
        raise ValueError(f"the config is not valid YAML: {e}") from None
    if not isinstance(raw, dict):
        raise ValueError("the config must be a YAML mapping (building:, elevator:, anchor:, calendar:)")
    return raw


def phone_settings(raw: dict) -> dict:
    ph = raw.get("phone") or {}
    if not isinstance(ph, dict):
        raise ValueError("phone: must be a mapping")
    unknown = set(ph) - set(PHONE_DEFAULTS)
    if unknown:
        raise ValueError(f"phone: unknown keys {sorted(unknown)} (known: {sorted(PHONE_DEFAULTS)})")
    out = PHONE_DEFAULTS | ph
    if out["feature_log"] is False:  # YAML reads a bare off as false
        out["feature_log"] = "off"
    if out["feature_log"] not in ("off", "shabbat", "spectra"):
        raise ValueError("phone.feature_log must be off, shabbat or spectra")
    for k in ("learn_min_minutes", "learn_every_minutes", "min_cycle_seconds", "feature_log_hours"):
        if not float(out[k]) > 0:
            raise ValueError(f"phone.{k} must be > 0")
    if not 0 <= float(out["leave_buffer_seconds"]) <= 60:
        raise ValueError("phone.leave_buffer_seconds must be between 0 and 60")
    if not 30 <= float(out["min_cycle_seconds"]) <= 1800:
        raise ValueError("phone.min_cycle_seconds must be between 30 and 1800")
    return out


def knows_sound(raw: dict) -> bool:
    """The config names the sound itself: skip learning."""
    d = raw.get("detector")
    return isinstance(d, dict) and "band_hz" in d


def _section(raw: dict, key: str) -> dict:
    v = raw.get(key)
    return v if isinstance(v, dict) else {}


def layout_known(raw: dict) -> bool:
    """The config describes the building (floors and the elevator's route), not only this floor."""
    return bool(_section(raw, "building").get("floors")) and bool(_section(raw, "elevator").get("route"))


def place_known(raw: dict) -> bool:
    c = _section(raw, "calendar")
    return c.get("latitude") is not None and c.get("longitude") is not None


def _cycle_only(raw: dict) -> dict:
    """This floor and one stop for the rest of the round, so the model's time at this floor is the
    real dwell (not stretched to fill the cycle)."""
    e, a = _section(raw, "elevator"), _section(raw, "anchor")
    mine = str(a.get("floor") if a.get("floor") not in (None, "") else HERE)
    rest = REST if mine != REST else "~~"
    cycle = float(e.get("cycle_seconds") or DEFAULTS["elevator"]["cycle_seconds"])
    dwell = float(e.get("dwell_seconds") or DEFAULTS["elevator"]["dwell_seconds"])
    leg, per = 12.1, 2.8  # one floor apart: a leg takes leg + per
    raw["building"] = {**_section(raw, "building"), "floors": [mine, rest], "default_floor": mine}
    raw["elevator"] = {**e, "route": [mine, rest], "dwell_seconds": dwell,
                       "dwell_overrides": {rest: max(dwell, cycle - dwell - 2 * (leg + per))},
                       "travel": {"leg_overhead_seconds": leg, "per_floor_seconds": per}}
    # the buzz warns that the doors are about to close
    raw["anchor"] = {"sound_before_doors_close_seconds": 1.0, **a, "floor": mine, "route_index": 0}
    return raw


def _default_place(raw: dict) -> dict:
    c = {**_section(raw, "calendar"), **DEFAULT_PLACE}
    c.setdefault("elevator_window", {"before_start_minutes": NO_PLACE_WINDOW_MINUTES,
                                     "after_end_minutes": NO_PLACE_WINDOW_MINUTES})
    raw["calendar"] = c
    return raw


def phone_config(raw_user: dict, data_dir: str, sample_rate: int, learned: dict | None) -> Config:
    raw = copy.deepcopy(raw_user)
    raw.pop("phone", None)
    if learned and not knows_sound(raw_user):
        raw = _deep_merge(raw, learned.get("config") or {})
    if not layout_known(raw_user):
        raw = _cycle_only(raw)
    if not place_known(raw_user):
        raw = _default_place(raw)
    if "name" not in _section(raw_user, "building"):
        raw["building"] = {**_section(raw, "building"), "name": ""}  # not the example building's name
    raw = _deep_merge(raw, _forced(data_dir, sample_rate))
    return config_from_dict(raw)


def accept(rep: dict) -> tuple[bool, str]:
    """Is a calibration report clear enough to apply with nobody to check it?"""
    if rep.get("error"):
        return False, rep["error"]
    a = rep.get("anchor") or {}
    if rep.get("method") == "faint":
        return True, "ok"  # it reports a cycle only after its own checks, round by round
    if a.get("count", 0) < ACCEPT_MIN_ANCHORS:
        return False, f"only {a.get('count', 0)} sounds on the cycle (need {ACCEPT_MIN_ANCHORS})"
    std = rep.get("cycle_std")
    if std is None or std > ACCEPT_MAX_CYCLE_STD:
        return False, f"the cycle is not steady (spread {std} s)"
    sim = a.get("self_similarity_min")
    if sim is None or sim < ACCEPT_MIN_SELF_SIMILARITY:
        return False, f"the sounds on the cycle do not sound alike (min similarity {sim})"
    return True, "ok"


def _text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("not a text file (UTF-8)") from None


def check_config(text: str, sample_rate: int = 16000) -> dict:
    """The building config as the phone would run it; ValueError (with every problem) if it
    could not."""
    raw = parse_user_config(text)
    phone_settings(raw)
    phone_config(raw, "/data", sample_rate, None)
    return raw


# ---------------------------------------------------------------- the setup form
_RANGE = re.compile(r"^(-?\d+)\s*[-\u2013]\s*(-?\d+)$")


class FormError(ValueError):
    """A setup-form mistake: the page shows it in its own language (phone.form.err.<code>), with
    the English text as the fallback."""

    def __init__(self, code: str, text: str, **params) -> None:
        self.code, self.params = code, params
        super().__init__(f"form:{code}:{json.dumps(params, ensure_ascii=False)}:{text}")


def parse_floors(text: str) -> list[str]:
    """ "0-8", "-1, 0, 1, 2" or "G, 1-5": a list of floor names (a range of numbers counts up or down)."""
    out: list[str] = []
    for tok in re.split(r"[,\s]+", str(text or "").strip()):
        if not tok:
            continue
        m = _RANGE.match(tok)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if abs(b - a) > 300:
                raise FormError("too_many", f"{tok}: too many floors", range=tok)
            step = 1 if b >= a else -1
            out += [str(i) for i in range(a, b + step, step)]
        else:
            out.append(tok)
    return out


def _floors_text(floors: list) -> str:
    f = [str(x) for x in floors]
    try:
        n = [int(x) for x in f]
    except ValueError:
        return ", ".join(f)
    if len(n) > 2 and all(b - a == 1 for a, b in zip(n, n[1:], strict=False)) and [str(x) for x in n] == f:
        return f"{n[0]}-{n[-1]}"
    return ", ".join(f)


def up_and_down(floors: list[str]) -> list[str]:
    """Every floor on the way up, and every floor between on the way down."""
    return list(floors) + list(floors[-2:0:-1])


def config_form(text: str) -> dict:
    """The fields of the phone's setup screens, from a config (what they cannot show stays in
    the config and is kept when they save)."""
    raw = parse_user_config(text)
    b, e, a, c = (_section(raw, k) for k in ("building", "elevator", "anchor", "calendar"))
    name = b.get("name")
    if isinstance(name, dict):
        name = next(iter(name.values()), "")
    floors = [str(x) for x in b.get("floors") or []]
    route = [str(x) for x in e.get("route") or []]
    stops = e.get("dwell_overrides") if isinstance(e.get("dwell_overrides"), dict) else {}
    out = {
        "name": str(name or ""),
        "floor": "" if a.get("floor") is None else str(a["floor"]),
        "layout": layout_known(raw),
        "floors": _floors_text(floors) if floors else "",
        "floor_list": floors,
        "route_kind": "custom" if route and route != up_and_down(floors) else "updown",
        "route": ", ".join(route),
        "route_list": route,
        "dwell": e.get("dwell_seconds"),
        "stops": {str(k): v for k, v in stops.items()},
        "place": "",
        "candle": c.get("candle_lighting_minutes"),
    }
    if place_known(raw):
        out.update(place=str(c.get("place") or "other"), latitude=c["latitude"], longitude=c["longitude"],
                   israel=bool(c.get("israel", True)))
    return out


def _num(v, what: str, lo: float, hi: float) -> float | None:
    """what: the form field (dwell, latitude, longitude, candle)."""
    if v in (None, ""):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise FormError("not_number", f"{what}: not a number ({v})", what=what, value=str(v)) from None
    if not lo <= x <= hi:
        raise FormError("range", f"{what}: must be between {lo:g} and {hi:g}", what=what, lo=f"{lo:g}", hi=f"{hi:g}")
    return int(x) if x == int(x) else x


def _floor_list(v) -> list[str]:
    """Floors or stops from the page: a list, or text such as "0-8" or "G, 1-5"."""
    if isinstance(v, (list, tuple)):
        return [str(x).strip() for x in v if str(x).strip()]
    return parse_floors(v)


def form_config(text: str, form: dict | str) -> str:
    """The config with the setup screens' fields written in (other keys are kept); checked like an
    import. Only the groups the form carries change: "name"; "layout" (with floor, floors, route,
    dwell and stops, the longer stops as {floor: seconds}); "dwell"; "place" (with its
    coordinates and candle lighting); "test_data" (true/false: phone.feature_log shabbat/off)."""
    if isinstance(form, str):
        form = json.loads(form)
    raw = parse_user_config(text) if (text or "").strip() else {}
    b, e, a, c = (dict(_section(raw, k)) for k in ("building", "elevator", "anchor", "calendar"))
    if "name" in form:
        name = str(form.get("name") or "").strip()
        if name:
            b["name"] = name
        else:
            b.pop("name", None)
    if "layout" in form or "floor" in form:
        floor = str(form.get("floor") or "").strip()
        old_route = e.get("route")
        if form.get("layout"):
            floors = _floor_list(form.get("floors"))
            if len(floors) < 2:
                raise FormError("floors_few", "Floors: enter at least two floors, bottom to top (for example 0-8)")
            if len(set(floors)) != len(floors):
                raise FormError("floors_twice", "Floors: each floor may appear only once")
            route = up_and_down(floors) if form.get("route_kind", "updown") == "updown" else _floor_list(form.get("route"))
            if len(set(route)) < 2:
                raise FormError("route_few", "Route: the elevator needs at least two stops")
            unknown = [f for f in route if f not in floors]
            if unknown:
                raise FormError("route_unknown", f"Route: {', '.join(unknown)} is not one of the floors",
                                floors=", ".join(unknown))
            if any(route[i] == route[(i + 1) % len(route)] for i in range(len(route))):
                raise FormError("route_repeat", "Route: the same floor cannot come twice in a row")
            if not floor:
                raise FormError("floor_needed", "Your floor: needed with the building's floors")
            if floor not in floors:
                raise FormError("floor_not_in", f"Your floor: {floor} is not one of the floors ({', '.join(floors)})",
                                floor=floor, floors=", ".join(floors))
            if floor not in route:
                raise FormError("floor_not_on_route", f"Your floor: the elevator does not stop at {floor} on this route",
                                floor=floor)
            b["floors"] = floors
            b["default_floor"] = floor  # the screen opens on this phone's floor
            e["route"] = route
            if "stops" in form:
                stops = {}
                for k, v in (form.get("stops") or {}).items():
                    if str(k) not in floors:
                        continue
                    stops[str(k)] = _num(v, "stop", 2, 600)
                e["dwell_overrides"] = {k: v for k, v in stops.items() if v is not None}
            else:
                # (written even when empty: the defaults hold the example building's lobby)
                e["dwell_overrides"] = {k: v for k, v in (e.get("dwell_overrides") or {}).items() if str(k) in floors}
        else:
            for k in ("floors", "default_floor"):
                b.pop(k, None)
            for k in ("route", "dwell_overrides", "travel"):
                e.pop(k, None)
        if e.get("route") != old_route or floor != str(a.get("floor")):
            a.pop("route_index", None)
        if form.get("layout") and e["route"].count(floor) > 1 and a.get("route_index") is None:
            # it stops here twice a round (up and down): the first visit, until someone says otherwise
            a["route_index"] = e["route"].index(floor)
        if floor:
            a["floor"] = floor
        else:
            a.pop("floor", None)
    if "dwell" in form:
        dwell = _num(form.get("dwell"), "dwell", 2, 300)
        if dwell is None:
            e.pop("dwell_seconds", None)
        else:
            e["dwell_seconds"] = dwell
    if "test_data" in form:  # the switch for feature_log: shabbat
        ph = dict(_section(raw, "phone"))
        if form.get("test_data"):
            ph["feature_log"] = "shabbat"
        else:
            ph.pop("feature_log", None)
        if ph:
            raw["phone"] = ph
        else:
            raw.pop("phone", None)
    if "place" in form:
        place = str(form.get("place") or "")
        if place:
            lat = _num(form.get("latitude"), "latitude", -90, 90)
            lon = _num(form.get("longitude"), "longitude", -180, 180)
            if lat is None or lon is None:
                raise FormError("coords", "Place: enter both latitude and longitude, or choose a city")
            c.update(latitude=lat, longitude=lon, israel=bool(form.get("israel", True)))
            if place == "other":
                c.pop("place", None)
            else:
                c["place"] = place
            for k in ("elevation_m", "timezone"):
                if form.get(k) not in (None, ""):
                    c[k] = form[k]
            candle = _num(form.get("candle"), "candle", 0, 120)
            if candle is not None:
                c["candle_lighting_minutes"] = candle
        else:
            for k in ("latitude", "longitude", "elevation_m", "place", "candle_lighting_minutes", "israel"):
                c.pop(k, None)
    for k, v in (("building", b), ("elevator", e), ("anchor", a), ("calendar", c)):
        if v:
            raw[k] = v
        else:
            raw.pop(k, None)
    order = ["building", "elevator", "anchor", "calendar"]
    raw = {k: raw[k] for k in order if k in raw} | {k: v for k, v in raw.items() if k not in order}
    head = ("# The building this phone listens in (written by the setup screens; any key may be edited here).\n"
            "# Without building.floors and elevator.route the phone times only its own floor; without\n"
            "# calendar.latitude/longitude no Shabbat times are shown.\n")
    body = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=None, width=100) if raw else ""
    out = head + body
    check_config(out)
    return out


# what a learned-sound file may set (learned_overrides writes these and nothing else)
LEARNED_KEYS = {"elevator": {"cycle_seconds", "travel"}, "detector": {"band_hz", "threshold_db", "release_db", "smooth_seconds",
                                                                         "minus_room", "beeps", "rounds_only", "min_event_seconds"}}


def check_learned(text: str, sample_rate: int = 16000) -> dict:
    """A `learned.json` someone picked: the same shape the phone writes, with values it could use."""
    try:
        d = json.loads(text)
    except ValueError as e:
        raise ValueError(f"not a learned-sound file (bad JSON: {e})") from None
    if not isinstance(d, dict) or not isinstance(d.get("config"), dict):
        raise ValueError("not a learned-sound file (no \"config\")")
    c = d["config"]
    for sec, keys in c.items():
        if sec not in LEARNED_KEYS or not isinstance(keys, dict) or set(keys) - LEARNED_KEYS[sec]:
            raise ValueError(f"not a learned-sound file (unexpected {sec!r}: only "
                             f"{ {k: sorted(v) for k, v in LEARNED_KEYS.items()} })")
    try:
        cycle = float(c["elevator"]["cycle_seconds"])
        lo, hi = (float(x) for x in c["detector"]["band_hz"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("not a learned-sound file (needs elevator.cycle_seconds and detector.band_hz)") from None
    if not 30 <= cycle <= 1800:
        raise ValueError(f"learned cycle {cycle} s is outside 30-1800 s")
    if not 0 <= lo < hi <= sample_rate / 2:
        raise ValueError(f"learned band {lo:g}-{hi:g} Hz does not fit a {sample_rate} Hz microphone")
    phone_config({}, "/data", sample_rate, d)  # the full validation, on the example building
    summary_ = d.get("summary") if isinstance(d.get("summary"), dict) else {}
    return {"at": float(d.get("at") or 0), "config": c, "summary": summary_}


IMPORT_MAX_BYTES = 300 * 1024 * 1024  # a backup with 36 h of band features is about 50 MB
_BACKUP_DATA = {"learn": re.compile(r"^\d{8}-\d{6}\.(json|txt)$"), "features": re.compile(r"^\d{1,12}\.npz$")}


def import_file(data_dir: str, kind: str, data, sample_rate: int = 16000) -> dict:
    """Check a file the user picked and put it in place; nothing is written unless all of it
    checks out. Returns {"config": the config text to save (or None), "message"}; the page saves
    the config and reloads, and the phone starts again from what is on disk.

    kind: config (a building config, also learned-config.yaml), learned (learned.json) or
    backup (the zip from `export_bundle`)."""
    if hasattr(data, "to_py"):
        data = data.to_py()
    data = bytes(data)
    if len(data) > IMPORT_MAX_BYTES:
        raise ValueError("the file is too large")
    d = Path(data_dir)
    if kind == "config":
        text = _text(data)
        raw = check_config(text, sample_rate)
        return {"config": text, "message": "config loaded" + (" (with the sound: no learning)" if knows_sound(raw) else "")}
    if kind == "learned":
        learned = check_learned(_text(data), sample_rate)
        _put_learned(d, learned)
        return {"config": None, "message": "learned sound loaded"}
    if kind == "backup":
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise ValueError("not a zip file") from None
        with z:
            names = set(z.namelist())
            if sum(i.file_size for i in z.infolist()) > IMPORT_MAX_BYTES:
                raise ValueError("the backup is too large")
            # an older backup has no learned.json, but its learned-config.yaml carries the same values
            cfg_name = "config.yaml" if "learned.json" in names or "learned-config.yaml" not in names else "learned-config.yaml"
            if cfg_name not in names:
                raise ValueError("not a backup from this app (no config.yaml in it)")
            text = _text(z.read(cfg_name))
            check_config(text, sample_rate)
            learned = check_learned(_text(z.read("learned.json")), sample_rate) if "learned.json" in names else None
            extra = []
            for n in sorted(names):
                sub, _, base = n.partition("/")
                if sub in _BACKUP_DATA and _BACKUP_DATA[sub].match(base):
                    extra.append((sub, base, z.read(n)))
        # all checked: write
        _put_learned(d, learned)  # none in the backup: learn again, as the backup's phone did
        for sub, base, blob in extra:
            (d / sub).mkdir(parents=True, exist_ok=True)
            (d / sub / base).write_bytes(blob)
        return {"config": text, "message": f"backup restored ({len(extra)} data files)"}
    raise ValueError(f"unknown file kind {kind!r}")


def _put_learned(d: Path, learned: dict | None) -> None:
    d.mkdir(parents=True, exist_ok=True)
    if learned:
        (d / LEARNED_FILE).write_text(json.dumps(learned), encoding="utf-8")
    else:
        (d / LEARNED_FILE).unlink(missing_ok=True)
    # the saved phase belongs to the old sound and cycle: start from the next buzz
    (d / "state.json").unlink(missing_ok=True)


def learned_overrides(rep: dict) -> dict:
    """Config keys to apply from an accepted report (no spectral signature: the sync engine
    learns its own reference sound and judges by phase too)."""
    s = rep["suggestion"]
    d = s["detector"]
    out = {"elevator": {"cycle_seconds": s["elevator"]["cycle_seconds"]},
           "detector": {k: d[k] for k in ("band_hz", "threshold_db", "release_db", "smooth_seconds",
                                          "minus_room", "beeps", "rounds_only", "min_event_seconds") if k in d}}
    rf = rep.get("route_fit") or {}
    if rf.get("matched_floors", 0) >= 3 and (rf.get("rms_residual") or 99) <= 3.0 and "travel" in s["elevator"]:
        out["elevator"]["travel"] = s["elevator"]["travel"]
    return out


def analyse(feat: Features, cfg: Config, fit: bool, lag_min: int) -> tuple[dict, bool, str]:
    """(report, accepted, why): loud buzzes first, then a faint one by its repetition alone."""
    i = int(np.searchsorted(feat.times, feat.times[-1] - LOUD_KEEP_SECONDS))
    recent = Features(feat.sr, feat.times[i:], feat.excess[i:], feat.files)
    rep = calibrate_features(recent, cfg, fit=fit, lag_min=lag_min, min_anchors=ACCEPT_MIN_ANCHORS)
    ok, why = accept(rep)
    if ok:
        return rep, ok, why
    faint = calibrate_faint(feat, lag_min=lag_min)
    ok2, why2 = accept(faint)
    if ok2:
        return faint, ok2, why2
    rep["faint"] = faint
    return rep, ok, why


def confirmed(rep: dict, before: float | None) -> tuple[bool, float | None, str]:
    """A faint sound that only just passed must be found again by the next attempt.
    Returns (use it now, the cycle to look for next time, why not)."""
    if rep.get("method") != "faint" or rep.get("sure"):
        return True, None, "ok"
    c = float(rep["cycle_seconds"])
    if before is not None and abs(c - before) <= max(1.0, 0.003 * c):
        return True, None, "ok"
    return False, c, f"a faint sound every {c:g} s; checking it again with more audio"


def summary(rep: dict) -> dict:
    a = rep.get("anchor") or {}
    return {"error": rep.get("error"), "cycle_seconds": rep.get("cycle_seconds"),
            "cycle_std": rep.get("cycle_std"), "band_hz": rep.get("anchor_band_hz"),
            "sounds": a.get("count"), "median_peak_db": a.get("median_peak_db"),
            "median_duration_s": a.get("median_duration_s"),
            "self_similarity_min": a.get("self_similarity_min"),
            "threshold_db": a.get("recommended_threshold_db"), "found_at_db": rep.get("anchor_level_db"),
            "audio_hours": rep.get("audio_hours")}


class FeatureBuffer:
    """The last hours of 0.1 s band features (float16), for learning."""

    def __init__(self, sample_rate: int, keep_seconds: float = LEARN_KEEP_SECONDS) -> None:
        self.sr = sample_rate
        self.nb = int(min(LEARN_MAX_HZ, sample_rate / 2) // BAND_HZ)
        self.keep = keep_seconds
        self._t: list[np.ndarray] = []
        self._x: list[np.ndarray] = []
        self.frames = 0

    def add(self, times: np.ndarray, excess: np.ndarray) -> None:
        self._t.append(np.asarray(times, np.float64).copy())
        self._x.append(excess[:, : self.nb].astype(np.float16))
        self.frames += len(times)
        while len(self._t) > 1 and self._t[-1][-1] - self._t[0][-1] > self.keep:
            self.frames -= len(self._t[0])
            self._t.pop(0)
            self._x.pop(0)

    @property
    def seconds(self) -> float:
        return self.frames * 0.1

    def features(self) -> Features | None:
        if not self._t:
            return None
        t = np.concatenate(self._t)
        x = np.concatenate(self._x)
        first = int(np.searchsorted(t, t[-1] - self.keep))  # add() drops whole blocks only
        t, x = t[first:], x[first:]
        self.frames = len(t)
        self._t, self._x = [t], [x]  # compact
        return Features(self.sr, t, x, [])

    def clear(self) -> None:
        self._t, self._x, self.frames = [], [], 0


class FeatureLog:
    """`phone.feature_log: spectra`: the band features on disk, in 10-minute .npz segments.

    Each holds t0 (epoch of the first frame), dt (float32 offsets), excess (uint8 quarter-dB
    steps, bands of 100 Hz up to 4 kHz) and sr. About 1.4 MB per hour before compression.
    """

    def __init__(self, directory: Path, sample_rate: int, keep_hours: float, per_span: bool = False,
                 max_mb: float = FEATURE_LOG_MAX_MB) -> None:
        self.dir = directory / "features"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.sr = sample_rate
        self.nb = int(min(LEARN_MAX_HZ, sample_rate / 2) // BAND_HZ)
        self.keep = keep_hours * 3600
        self.per_span = per_span  # feature_log: shabbat (see begin_span; prune keeps everything)
        self.max_bytes = max_mb * 1e6
        self.full = self.size() >= self.max_bytes
        self._t: list[np.ndarray] = []
        self._x: list[np.ndarray] = []
        self._start: float | None = None

    def size(self) -> int:
        return sum(p.stat().st_size for p in self.dir.glob("*.npz"))

    def span(self) -> dict | None:
        try:
            return json.loads((self.dir / SPAN_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def begin_span(self, span) -> bool:
        """feature_log: shabbat: the first frame of a new Shabbat (elevator window) replaces the
        last one's features. True when that happened."""
        old = self.span()
        if old and old.get("window_start") == span.window_start:
            return False
        self._t, self._x, self._start = [], [], None
        for p in self.dir.glob("*.npz"):
            p.unlink(missing_ok=True)
        info = {"window_start": span.window_start, "window_end": span.window_end, "start": span.start,
                "end": span.end, "days": span.days}
        (self.dir / SPAN_FILE).write_text(json.dumps(info), encoding="utf-8")
        self.full = False
        return True

    def add(self, times: np.ndarray, excess: np.ndarray) -> None:
        if self.full:
            return
        if self._start is None:
            self._start = float(times[0])
        self._t.append(np.asarray(times, np.float64).copy())
        self._x.append(np.clip(np.round(excess[:, : self.nb] * FEATURE_SCALE), 0, 255).astype(np.uint8))
        if times[-1] - self._start >= FEATURE_SEGMENT_SECONDS:
            self.flush()
            self._t, self._x, self._start = [], [], None

    def flush(self) -> None:
        """Write the current segment (again, if it was written partly before)."""
        if not self._t:
            return
        t = np.concatenate(self._t)
        np.savez_compressed(self.dir / f"{int(self._start)}.npz", t0=np.float64(t[0]),
                            dt=(t - t[0]).astype(np.float32), excess=np.concatenate(self._x),
                            sr=np.int32(self.sr), scale=np.float32(FEATURE_SCALE))
        if self.size() >= self.max_bytes:  # the cap: stop here (the start of Shabbat matters most)
            self.full = True
            log.warning("feature log: %.0f MB reached, not keeping more", self.max_bytes / 1e6)

    def summary(self) -> dict:
        files = sorted(self.dir.glob("*.npz"))
        return {"bytes": self.size(), "segments": len(files), "full": self.full, "span": self.span(),
                "first": int(files[0].stem) if files else None, "last": int(files[-1].stem) if files else None}

    def prune(self, now: float) -> None:
        if self.per_span:  # kept until the next Shabbat starts (begin_span)
            return
        for p in self.dir.glob("*.npz"):
            try:
                if int(p.stem) < now - self.keep:
                    p.unlink()
            except (ValueError, OSError):
                pass


def load_feature_segments(files: list[tuple[str, bytes]]) -> Features:
    """Features from FeatureLog segments [(name, npz bytes)], in time order."""
    segs = []
    for _name, data in files:
        z = np.load(io.BytesIO(data))
        t = float(z["t0"]) + z["dt"].astype(np.float64)
        x = (z["excess"].astype(np.float32) / float(z["scale"])).astype(np.float16)
        segs.append((t, x, int(z["sr"])))
    if not segs:
        raise FileNotFoundError("no feature segments (features/*.npz): was phone.feature_log: spectra set?")
    segs.sort(key=lambda s: s[0][0])
    srs = {s[2] for s in segs}
    if len(srs) != 1:
        raise ValueError(f"segments with different sample rates: {sorted(srs)}")
    return Features(srs.pop(), np.concatenate([s[0] for s in segs]), np.concatenate([s[1] for s in segs]), [])


class Phone:
    def __init__(self, config_yaml: str, data_dir: str = "/data", sample_rate: int = 16000,
                 clock: Clock | None = None) -> None:
        self.config_text = config_yaml
        self.raw_user = parse_user_config(config_yaml)
        self.settings = phone_settings(self.raw_user)
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.sr = int(sample_rate)
        self.clock = clock or RealClock()
        self.learned = self._load_learned()
        self.store: StateStore | None = None
        self.buffer = FeatureBuffer(self.sr)
        mode = self.settings["feature_log"]
        self.feature_log = (FeatureLog(self.dir, self.sr, float(self.settings["feature_log_hours"]),
                                       per_span=mode == "shabbat") if mode != "off" else None)
        self.last_try: float | None = None
        self.last_result: dict | None = None
        self.maybe: float | None = None  # a faint sound's cycle, waiting for the next attempt to agree
        self.watching = False  # buffering for a re-check (see _recheck_due)
        self.last_recheck: float | None = None
        self._last_hourly = time.time()
        self._build()
        if self.learning and self.feature_log:
            self._restore_buffer()

    # ------------------------------------------------------------ setup
    def _load_learned(self) -> dict | None:
        try:
            return json.loads((self.dir / LEARNED_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def _build(self) -> None:
        cfg = phone_config(self.raw_user, str(self.dir), self.sr, self.learned)
        if self.store is None:
            self.store = StateStore(cfg.storage["data_dir"], int(cfg.storage["event_log_days"]))
        self.learning = not knows_sound(self.raw_user) and not self.learned
        if self.learning:
            self.store.save_state({})  # nothing learned yet: no old phase to restore
        self.svc = Service(cfg, self.clock, self.store)
        if self.learning:
            self.svc.pipeline.sync = None  # predict nothing until the sound is known
        self.svc.pipeline.on_frames = self._on_frames
        self.store.add_event({"type": "start", "at": self.clock.now(), "learning": self.learning})

    def _restore_buffer(self) -> None:
        """After a reload while learning: take the logged features back (feature_log: spectra),
        so the hour heard so far is not lost."""
        since = self.clock.now() - LEARN_KEEP_SECONDS
        files = [(p.name, p.read_bytes()) for p in sorted(self.feature_log.dir.glob("*.npz"))
                 if p.stem.isdigit() and int(p.stem) >= since - FEATURE_SEGMENT_SECONDS]
        if not files:
            return
        try:
            f = load_feature_segments(files)
        except (OSError, ValueError, KeyError) as e:
            log.warning("could not restore the learning features: %s", e)
            return
        if f.sr != self.sr:
            return
        keep = f.times >= since
        if keep.any():
            self.buffer.add(f.times[keep], f.excess[keep].astype(np.float32))
            log.info("learning: restored %.0f min of features", self.buffer.seconds / 60)

    def _on_frames(self, times: np.ndarray, excess: np.ndarray) -> None:
        if self.learning or self.watching:
            self.buffer.add(times, excess)
        if self.feature_log:
            fl = self.feature_log
            if fl.per_span:  # only inside the elevator window: never the weekday home
                cal = self.svc.calendar
                span = cal.current_span(float(times[-1])) if cal.enabled else None
                if span is None:
                    return
                if fl.begin_span(span):
                    self.store.add_event({"type": "test_data", "at": float(times[0]), "state": "new_shabbat",
                                          "window_start": span.window_start})
            fl.add(times, excess)

    @property
    def cfg(self) -> Config:
        return self.svc.cfg

    # ------------------------------------------------------------ audio and time
    def push(self, pcm, t_first: float, new_session: bool = False) -> None:
        if hasattr(pcm, "to_py"):  # a JS Int16Array proxy
            pcm = pcm.to_py()
        samples = np.frombuffer(pcm, dtype="<i2")
        self.svc.ingest.feed(samples, float(t_first), bool(new_session))

    def tick(self) -> int:
        now = self.clock.now()
        self.svc.tick()
        if time.time() - self._last_hourly > 3600:
            self._last_hourly = time.time()
            self.store.prune(now)
            if self.feature_log:
                self.feature_log.prune(now)
            self.save()
        st = self.settings
        if self.learning and self.buffer.seconds >= 60 * float(st["learn_min_minutes"]) and (
                self.last_try is None or now - self.last_try >= 60 * float(st["learn_every_minutes"])):
            self.learn_now()
        elif self.learned and not self.learning and self._recheck_due(now):
            self.recheck()
        return self.svc.version

    def save(self) -> None:
        if not self.learning:
            self.store.save_state(self.svc.sync.snapshot())
        if self.feature_log:
            self.feature_log.flush()

    # ------------------------------------------------------------ learning
    def learn_now(self) -> dict:
        """Analyse the buffered features; apply the result if it is clear."""
        now = self.clock.now()
        self.last_try = now
        feat = self.buffer.features()
        if feat is None or len(feat.times) < 600:
            self.last_result = {"accepted": False, "why": "not enough audio yet", "at": now}
            return self.last_result
        try:
            rep, ok, why = analyse(feat, self.cfg, layout_known(self.raw_user), int(self.settings["min_cycle_seconds"]))
        except Exception as e:  # noqa: BLE001 - a failed attempt must not stop the tracker
            log.exception("learning failed")
            rep = {"error": f"{type(e).__name__}: {e}"}
            ok, why = accept(rep)
        if ok:
            ok, self.maybe, why = confirmed(rep, self.maybe)
        else:
            self.maybe = None
        self.last_result = {"accepted": ok, "why": why, "at": now, **summary(rep)}
        self.store.add_event({"type": "learn", **self.last_result})
        self._save_report(rep, ok, why, now)
        log.info("learning: %s (%s)", "accepted" if ok else "not yet", why)
        if ok:
            self.learned = {"at": now, "config": learned_overrides(rep), "summary": summary(rep)}
            (self.dir / LEARNED_FILE).write_text(json.dumps(self.learned), encoding="utf-8")
            self.buffer.clear()
            self._build()
        return self.last_result

    def _recheck_due(self, now: float) -> bool:
        """Buffer while the elevator is expected and nothing was heard since the window opened;
        due once an hour of that is buffered (then every learn_every_minutes)."""
        cal = self.svc.calendar
        span = cal.current_span(now) if cal.enabled else None  # no calendar: no window to judge by
        last = self.svc.sync.last_sync_at
        watch = span is not None and (last is None or last < span.window_start)
        if watch != self.watching:
            self.watching = watch
            self.buffer.clear()
            self.last_recheck = None
        return watch and self.buffer.seconds >= RECHECK_AFTER_SECONDS and (
            self.last_recheck is None or now - self.last_recheck >= 60 * float(self.settings["learn_every_minutes"]))

    def recheck(self) -> dict:
        """Learn again from the silent hour (the phone may have been moved): take the new band and
        level only if the cycle is the one learned before, so it is the same elevator."""
        now = self.clock.now()
        self.last_recheck = now
        feat = self.buffer.features()
        try:
            rep, ok, why = analyse(feat, self.cfg, False, int(self.settings["min_cycle_seconds"]))
        except Exception as e:  # noqa: BLE001 - a failed attempt must not stop the tracker
            log.exception("re-check failed")
            rep = {"error": f"{type(e).__name__}: {e}"}
            ok, why = accept(rep)
        old = float(self.learned["config"]["elevator"]["cycle_seconds"])
        if ok and abs(float(rep["cycle_seconds"]) - old) > max(3.0, RECHECK_CYCLE_TOLERANCE * old):
            ok, why = False, f"a cycle of {rep['cycle_seconds']} s, not the learned {old:g} s"
        result = {"accepted": ok, "why": why, "at": now, "recheck": True, **summary(rep)}
        self.store.add_event({"type": "learn", **result})
        self._save_report(rep, ok, why, now)
        log.info("re-check after a silent hour: %s (%s)", "new sound taken" if ok else "kept", why)
        if ok:
            self.learned["config"]["detector"] = learned_overrides(rep)["detector"]
            self.learned["rechecked_at"] = now
            self.learned["summary"] = summary(rep)
            (self.dir / LEARNED_FILE).write_text(json.dumps(self.learned), encoding="utf-8")
            self.store.save_state({})  # the saved reference sound is the old spot's
            self.watching = False
            self.buffer.clear()
            self._build()
        return result

    def _save_report(self, rep: dict, ok: bool, why: str, now: float) -> None:
        """The full calibrate report of every attempt (aggregates only: no audio, no frames)."""
        d = self.dir / "learn"
        d.mkdir(exist_ok=True)
        stem = dt.datetime.fromtimestamp(now, dt.UTC).strftime("%Y%m%d-%H%M%S")
        (d / f"{stem}.json").write_text(json.dumps({"accepted": ok, "why": why, "report": rep}, default=str),
                                        encoding="utf-8")
        try:
            text = format_report(rep, self.cfg.calendar["timezone"])
        except Exception:  # noqa: BLE001 - a partial report (an error) has no full text
            text = json.dumps(rep, indent=1, default=str)
        (d / f"{stem}.txt").write_text(f"accepted: {ok} ({why})\n\n{text}\n", encoding="utf-8")
        for old in sorted(d.glob("*.json"))[:-REPORTS_KEPT]:
            for p in (old, old.with_suffix(".txt")):
                p.unlink(missing_ok=True)

    def learned_config_yaml(self) -> str | None:
        """The config with what was learned written in: paste it back (or use it on a server) and
        the phone tracks with these values without learning again."""
        if not self.learned:
            return None
        raw = _deep_merge(copy.deepcopy(self.raw_user), self.learned["config"])
        s = self.learned.get("summary") or {}
        when = dt.datetime.fromtimestamp(self.learned["at"], dt.UTC).strftime("%Y-%m-%d %H:%M UTC")
        facts = [form.format(s[k]) for k, form in (
            ("cycle_seconds", "cycle {} s"), ("cycle_std", "spread {} s"), ("band_hz", "buzz {} Hz"),
            ("sounds", "{} sounds"), ("median_peak_db", "median peak +{} dB"), ("median_duration_s", "lasting {} s"),
            ("self_similarity_min", "min similarity {}"), ("found_at_db", "found among sounds over +{} dB"))
            if s.get(k) is not None]
        head = (f"# Learned by the phone {when}" + (": " + ", ".join(facts) if facts else "") + ".\n"
                "# With detector.band_hz set, the phone uses these values and does not learn again.\n")
        return head + yaml.safe_dump(raw, sort_keys=False, allow_unicode=True, default_flow_style=None, width=100)

    def export_bundle(self) -> bytes:
        """One zip, both a backup (`import_file(kind="backup")` restores it) and the data for
        tuning on a PC: the config, what was learned, every learning report, the event log and
        (with feature_log: spectra) the band features. Never audio."""
        if self.feature_log:
            self.feature_log.flush()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("config.yaml", self.config_text)
            z.writestr("info.json", json.dumps({"exported_at": self.clock.now(), "sample_rate": self.sr,
                                                "settings": self.settings, "phone": self.phone_view()},
                                               indent=1, default=str))
            z.writestr("events.jsonl", self.export_events())
            learned = self.learned_config_yaml()
            if learned:
                z.writestr("learned-config.yaml", learned)
                z.writestr(LEARNED_FILE, json.dumps(self.learned))
            for sub in ("learn", "features"):
                for p in sorted((self.dir / sub).glob("*")) if (self.dir / sub).exists() else []:
                    z.write(p, f"{sub}/{p.name}")
        return buf.getvalue()

    def export_test_data(self) -> bytes | None:
        """feature_log: shabbat: one zip to share for testing. The band features of the last
        Shabbat (loudness per 100 Hz band, 10 times a second: no audio, no speech), the learning
        reports, the event log, and the config without the building's name and coordinates."""
        if not self.feature_log or not any(self.feature_log.dir.glob("*.npz")):
            return None
        self.feature_log.flush()
        raw = copy.deepcopy(self.raw_user)
        (raw.get("building") or {}).pop("name", None)
        cal = raw.get("calendar") or {}
        for k in ("latitude", "longitude", "elevation_m", "place"):
            cal.pop(k, None)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("config.yaml", yaml.safe_dump(raw, sort_keys=False, allow_unicode=True) if raw else "")
            z.writestr("info.json", json.dumps({
                "exported_at": self.clock.now(), "sample_rate": self.sr, "kind": "test_data",
                "shabbat": self.feature_log.span(), "settings": self.settings,
                "learned": (self.learned or {}).get("summary")}, indent=1, default=str))
            z.writestr("events.jsonl", self.export_events())
            for sub in ("learn", "features"):
                for p in sorted((self.dir / sub).glob("*")) if (self.dir / sub).exists() else []:
                    z.write(p, f"{sub}/{p.name}")
        return buf.getvalue()

    def export_file(self, kind: str) -> bytes | None:
        """One file for the page to download or share: learned (learned.json), learned_config
        (the config with the learned values), events (JSON lines) or backup (the zip). None when
        there is nothing of that kind yet."""
        if kind == "learned":
            return json.dumps(self.learned, indent=1).encode() if self.learned else None
        if kind == "learned_config":
            text = self.learned_config_yaml()
            return text.encode() if text else None
        if kind == "events":
            return self.export_events().encode()
        if kind == "backup":
            return self.export_bundle()
        if kind == "test_data":
            return self.export_test_data()
        raise ValueError(f"unknown file kind {kind!r}")

    def relearn(self) -> None:
        """Forget the learned sound and start learning again."""
        try:
            (self.dir / LEARNED_FILE).unlink()
        except OSError:
            pass
        self.learned = None
        self.last_try = None
        self.last_result = None
        self.maybe = None
        self.watching = False
        self.buffer.clear()
        self._build()

    def phone_view(self) -> dict:
        lv = {"learning": self.learning, "buffered_minutes": round(self.buffer.seconds / 60, 1),
              "needed_minutes": float(self.settings["learn_min_minutes"]), "last_try": self.last_result,
              "feature_log": self.settings["feature_log"], "sound_in_config": knows_sound(self.raw_user),
              "test_data": self.feature_log.summary() if self.feature_log and self.feature_log.per_span else None,
              "anchor_floor": str(self.cfg.anchor["floor"])}
        if self.learned:
            c = self.learned.get("config") or {}
            lv["learned"] = {
                "at": self.learned.get("at"),
                "rechecked_at": self.learned.get("rechecked_at"),
                # an imported file may have no summary: the values themselves are in its config
                "cycle_seconds": (c.get("elevator") or {}).get("cycle_seconds"),
                "band_hz": (c.get("detector") or {}).get("band_hz"),
                **(self.learned.get("summary") or {}),
            }
        return lv

    # ------------------------------------------------------------ API
    def state(self) -> dict:
        st = self.svc.state()
        if self.learning and st["prediction"]["reason"] in ("no_sync", "elevator_paused", "stale"):
            st["prediction"]["reason"] = "learning"
        st["phone"] = self.phone_view()
        st["layout"] = {"floors_known": layout_known(self.raw_user),
                        "leave_buffer_seconds": float(self.settings["leave_buffer_seconds"])}
        if st["calendar"].get("enabled"):
            st["calendar"]["location_set"] = place_known(self.raw_user)
        return st

    def state_json(self) -> str:
        return json.dumps(self.state(), ensure_ascii=False, default=str)

    def get(self, path: str) -> tuple[int, dict]:
        u = urlsplit(path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        p = u.path.rstrip("/")
        if p.startswith("/api/v1"):
            p = p[len("/api/v1"):]

        def num(name: str, default: int, lo: int, hi: int) -> int:
            return max(lo, min(hi, int(q.get(name, default))))

        try:
            if p == "/state":
                return 200, self.state()
            if p == "/health":
                return 200, self.svc.health()
            if p == "/calendar":
                return 200, self.svc.calendar_view(num("days", 30, 1, 400))
            if p == "/events":
                return 200, self.svc.events_view(num("limit", 100, 1, 1000))
            if p == "/config/public":
                return 200, self.cfg.public()
            if p == "/debug":
                return 200, self.svc.debug_info() | {"phone": self.phone_view()}
            if p.startswith("/floors/"):
                return 200, self.svc.floor_state(p[len("/floors/"):])
        except KeyError:
            return 404, {"error": "unknown_floor"}
        except ValueError:
            return 400, {"error": "bad_query"}
        return 404, {"error": "not_found"}

    def get_json(self, path: str) -> str:
        status, body = self.get(path)
        return json.dumps({"status": status, "body": body}, ensure_ascii=False, default=str)

    def export_events(self, days: int = 14) -> str:
        """The event log as JSON lines, for checking on a PC (`report.py`)."""
        return "\n".join(json.dumps(e, default=str) for e in self.store.all_events(days, self.clock.now()))
