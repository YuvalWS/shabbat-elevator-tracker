"""The local dataset of buildings, for testing the learning on real homes (never committed).

  python tools/dataset.py add A phone1 elevator-test-data.zip --cycle 404.4 --note "Galaxy S24 FE"
  python tools/dataset.py add B phone1 data.zip --cycle 559.5 --cut "2026-01-02 20:35" "2026-01-02 21:15" --why alarm
  python tools/dataset.py check [A B ...]

test-data/buildings/<ID>/building.yaml describes the building; <phone>.npz holds the band levels of
one phone (no audio: speech cannot be heard from them). `check` replays each phone's Shabbat as the
app would: an attempt every half hour, then live tracking with what was learned.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
import zipfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import cache
from pathlib import Path

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shabbat_elevator_tracker import faint  # noqa: E402
from shabbat_elevator_tracker.calibrate import Features  # noqa: E402
from shabbat_elevator_tracker.config import config_from_dict  # noqa: E402
from shabbat_elevator_tracker.detector import Detector  # noqa: E402
from shabbat_elevator_tracker.embedded import (  # noqa: E402
    LEARN_KEEP_SECONDS,
    analyse,
    confirmed,
    learned_overrides,
    load_feature_segments,
)
from shabbat_elevator_tracker.sync import SyncEngine, SyncParams  # noqa: E402

DATASET = ROOT / "test-data" / "buildings"
SCALE = 4.0


def when(t: float) -> str:
    return dt.datetime.fromtimestamp(t).strftime("%a %H:%M")


def add(a) -> None:
    with zipfile.ZipFile(a.zip) as z:
        f = load_feature_segments([(Path(n).name, z.read(n)) for n in z.namelist()
                                   if n.startswith("features/") and n.endswith(".npz")])
    keep = np.ones(len(f.times), bool)
    cuts = []
    for c in a.cut or []:
        t0, t1 = (dt.datetime.fromisoformat(x).timestamp() for x in c)
        keep &= (f.times < t0) | (f.times >= t1)
        cuts.append({"from": c[0], "to": c[1], "why": a.why})
    d = DATASET / a.building
    d.mkdir(parents=True, exist_ok=True)
    t = f.times[keep]
    np.savez_compressed(d / f"{a.phone}.npz", t0=t[0], dt=(t - t[0]).astype(np.float32), sr=f.sr, scale=SCALE,
                        excess=np.clip(np.round(f.excess[keep].astype(np.float32) * SCALE), 0, 255).astype(np.uint8))
    p = d / "building.yaml"
    info = yaml.safe_load(p.read_text(encoding="utf-8")) if p.exists() else {"building": a.building, "phones": {}}
    if a.cycle:
        info["cycle_seconds"] = a.cycle
    info["phones"][a.phone] = {"from": when(t[0]), "to": when(t[-1]), "hours": round(len(t) / 36000, 1),
                               "note": a.note, "cut": cuts}
    p.write_text(yaml.safe_dump(info, sort_keys=False, allow_unicode=True), encoding="utf-8")
    print(f"{a.building}/{a.phone}: {len(t) / 36000:.1f} hours")


@cache
def load(path: Path) -> Features:
    z = np.load(path)
    return Features(int(z["sr"]), float(z["t0"]) + z["dt"].astype(np.float64),
                    z["excess"].astype(np.float32) / float(z["scale"]), [])


def attempt(path: Path, now: float) -> dict | None:
    """What the phone would learn at `now`, or None."""
    f = load(path)
    i, j = np.searchsorted(f.times, [now - LEARN_KEEP_SECONDS, now])
    if j - i <= 18000:
        return None
    rep, ok, _ = analyse(Features(f.sr, f.times[i:j], f.excess[i:j], []), config_from_dict({}), False, 90)
    return rep if ok else None


def learn(path: Path, pool: ProcessPoolExecutor) -> tuple[float | None, dict | None]:
    """(when, report) of the first attempt the phone would accept; four attempts are run at a time."""
    f, maybe = load(path), None
    tries = np.arange(f.times[0] + 3600, f.times[-1] + 60, 1800)
    for k in range(0, len(tries), 4):
        for now, rep in zip(tries[k:k + 4], pool.map(attempt, [path] * 4, tries[k:k + 4]), strict=False):
            if rep is None:
                maybe = None
                continue
            ok, maybe, _ = confirmed(rep, maybe)
            if ok:
                return float(now), rep
    return None, None


def track(path: Path, rep: dict) -> list[tuple[float, str, float | None, bool]]:
    """Live tracking over the whole recording: (time, state, last stop, stale) every minute."""
    f = load(path)
    cfg = config_from_dict(learned_overrides(rep))
    d = cfg.detector
    sync = SyncEngine(SyncParams.from_config(cfg))
    det = Detector.from_config(d)
    bands = np.arange(int(d["band_hz"][0] // 100), int(-(-d["band_hz"][1] // 100)))
    smooth = float(d["smooth_seconds"])
    live = faint.LiveScore(bands, smooth, bool(d["minus_room"]), bool(d["beeps"])) if smooth else None
    rounds = faint.RoundTracker(smooth) if smooth else None
    if rounds:
        sync.audible = rounds.audible
    full = np.zeros((50, f.sr // 200), np.float32)
    out = []
    for i in range(0, len(f.times), 50):
        t, x = f.times[i:i + 50], f.excess[i:i + 50]
        score, seen, heard = x[:, bands].mean(axis=1), x, t
        if live:
            score, seen = live.push(x)
            heard = t - live.delay
        full[:len(t), :seen.shape[1]] = seen
        now = float(t[-1])
        for c in det.push(heard, score, full[:len(t)]):
            if not (live and d["rounds_only"]):
                sync.candidate(c, now)
        if rounds:
            rounds.push(heard, score)
            rounds.push_room(t, x)
            if rounds.due(now) and (found := rounds.locate(sync.cycle)):
                sync.rounds(found, now)
        sync.tick(now, True, True)
        if i % 600 == 0:
            out.append((now, sync.state, sync.last_anchor, sync.is_stale(now)))
    return out


def check_phone(which: tuple[str, str], pool: ProcessPoolExecutor) -> dict:
    building, phone = which
    d = DATASET / building
    info = yaml.safe_load((d / "building.yaml").read_text(encoding="utf-8"))
    path = d / f"{phone}.npz"
    at, rep = learn(path, pool)
    res = {"building": building, "phone": phone, "true_cycle": info["cycle_seconds"], "learned_at": at, "cycle": None}
    if rep is None:
        return res
    states = pool.submit(track, path, rep).result()
    return res | {"cycle": rep["cycle_seconds"], "method": rep.get("method", "loud"), "after_h": (at - load(path).times[0]) / 3600,
                  "detector": learned_overrides(rep)["detector"], "states": states,
                  "locked": float(np.mean([s[1] == "locked" and not s[3] for s in states]))}


def phones(names: list[str] | None = None) -> list[tuple[str, str]]:
    return [(d.name, p.stem) for d in sorted(DATASET.iterdir()) if d.is_dir() and (not names or d.name in names)
            for p in sorted(d.glob("*.npz"))] if DATASET.is_dir() else []


def check(which: list[tuple[str, str]]) -> list[dict]:
    with ProcessPoolExecutor(5) as pool, ThreadPoolExecutor(4) as threads:
        return list(threads.map(lambda w: check_phone(w, pool), which))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("add")
    s.add_argument("building")
    s.add_argument("phone")
    s.add_argument("zip", type=Path)
    s.add_argument("--cycle", type=float)
    s.add_argument("--note", default="")
    s.add_argument("--cut", nargs=2, action="append", metavar=("FROM", "TO"), help="local times to leave out")
    s.add_argument("--why", default="")
    s = sub.add_parser("check")
    s.add_argument("buildings", nargs="*")
    a = ap.parse_args()
    if a.cmd == "add":
        return add(a)
    for r in check(phones(a.buildings)):
        got = "never learned" if r["cycle"] is None else (
            f"learned {when(r['learned_at'])} (after {r['after_h']:.1f} h), {r['cycle']} s ({r['method']}), "
            f"locked and recently heard {r['locked']:.0%} of the recording")
        print(f"{r['building']}/{r['phone']}: true cycle {r['true_cycle']} s; {got}")


if __name__ == "__main__":
    main()
