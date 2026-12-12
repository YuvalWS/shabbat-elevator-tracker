"""A phone-mode scenario that runs the same in CPython and in Pyodide (tools/pyodide_smoke.mjs).

An unfamiliar building (a 4-minute cycle and a buzz at 2.6-3.4 kHz, both unlike the
reference building) is synthesised for 1.7 hours and fed to `embedded.Phone` in 1 s chunks.
The phone must learn the sound from the first hour and then track it; its backup must restore
into an empty phone. Prints one JSON line
with what was learned and every sync, so the two runs can be compared exactly.

    python tools/phone_smoke.py
"""

from __future__ import annotations

import io
import json
import tempfile
import time
import zipfile

import yaml

from shabbat_elevator_tracker import synth
from shabbat_elevator_tracker.clock import ManualClock
from shabbat_elevator_tracker.config import config_from_dict
from shabbat_elevator_tracker.embedded import Phone, import_file

T0 = 1_800_000_000.0
SR = 8000
BUILDING = """
building: {name: "Other building", floors: ["0", "1", "2", "3", "4", "5"]}
elevator: {route: ["0", "1", "2", "3", "4", "5", "4", "3", "2", "1"], cycle_seconds: 240, dwell_overrides: {}}
anchor: {floor: "2", route_index: 2}
calendar: {enabled: false}
"""
BUZZ = (2600.0, 3400.0)


def run(duration: float = 1.7 * 3600, seed: int = 5) -> dict:
    cfg = config_from_dict({**yaml.safe_load(BUILDING), "audio": {"sample_rate": SR}})
    pl = synth.plan(cfg, duration, seed=seed, distractors_per_hour=15)
    for ev in pl.events:
        if ev.kind == "anchor":
            ev.band = BUZZ
    clock = ManualClock(T0)
    phone = Phone(BUILDING + "phone:\n  feature_log: spectra\n", tempfile.mkdtemp(), SR, clock)
    t_start = time.perf_counter()
    for t, x in synth.render(pl, seed=seed):
        clock.set(T0 + t + 1)
        phone.push(x.tobytes(), T0 + t, False)
        phone.tick()
    evs = phone.store.all_events(30, clock.now())
    backup = phone.export_file("backup")
    names = zipfile.ZipFile(io.BytesIO(backup)).namelist()
    restored = import_file(tempfile.mkdtemp(), "backup", backup, SR)
    return {
        "export": sorted({n.split("/")[0] + ("/" if "/" in n else "") for n in names}),
        "feature_segments": sum(n.startswith("features/") for n in names),
        "learned": phone.learned and phone.learned["config"],
        "restored": restored["message"],
        "syncs": [round(e["anchor_time"] - T0, 2) for e in evs if e["type"] in ("sync", "lock", "rephase")],
        "valid": phone.state()["prediction"]["valid"],
        "seconds": round(time.perf_counter() - t_start, 1),
    }


if __name__ == "__main__":
    print(json.dumps(run()))
