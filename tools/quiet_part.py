"""Take a part without speech out of raw recordings (local only: recordings are never committed).

  python tools/quiet_part.py OUT --from "2026-01-02 00:00" --minutes 90 --cycle 404.4 --buzz EPOCH WAV...

Every second in which something stands out across the speech range (a voice, a cough, a door) is
replaced by background from right beside it. Only the seconds around the known buzzes (one at
--buzz, then every --cycle) are left alone. It also writes check.wav: the loudest seconds that are
left, to listen to before using or sharing the part. No detector is certain; listen to it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import wave
from pathlib import Path

import numpy as np

HOP, WIN = 512, 1024
EDGES_HZ = np.array([200, 300, 400, 550, 700, 900, 1150, 1450, 1800, 2250, 2800, 3500])


def read(path: Path) -> tuple[int, np.ndarray]:
    with wave.open(str(path)) as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"{path.name}: expected 16-bit mono")
        return w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), "<i2")


def write(path: Path, sr: int, x: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(x.astype("<i2").tobytes())


def standing_out(x: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray]:
    """Per second: does anything stand out (bool), and how much (dB)."""
    n = (len(x) - WIN) // HOP + 1
    win = np.hanning(WIN).astype(np.float32)
    edges = EDGES_HZ * WIN // sr
    lags = slice(sr // 330, sr // 75)  # a voice's pitch
    level, voiced = [], []
    for i in range(0, n, 4096):
        m = min(4096, n - i)
        fr = np.lib.stride_tricks.sliding_window_view(x[i * HOP:(i + m - 1) * HOP + WIN], WIN)[::HOP].astype(np.float32)
        p = np.abs(np.fft.rfft(fr * win, axis=1)) ** 2
        level.append(10 * np.log10(np.stack([p[:, a:b].mean(axis=1) for a, b in zip(edges, edges[1:], strict=False)], 1) + 1))
        p[:, :6] = 0
        p[:, 230:] = 0
        r = np.fft.irfft(p, axis=1)
        voiced.append(r[:, lags].max(axis=1) / np.maximum(r[:, 0], 1e-9))
    e, v = np.concatenate(level), np.concatenate(voiced)
    k = int(30 * sr / HOP)
    ex = np.empty_like(e)
    for i in range(0, len(e), k):
        ex[i:i + k] = e[i:i + k] - np.percentile(e[max(0, i - k):i + 2 * k], 30, axis=0)
    wide = (ex > 6).sum(axis=1)
    hit = (wide >= 5) | ((wide >= 3) & (v > 0.55))
    sec = (np.arange(len(hit)) * HOP // sr).astype(int)
    size = len(x) // sr + 1
    much = np.zeros(size)
    np.maximum.at(much, sec, np.median(ex, axis=1))
    return np.bincount(sec, hit, minlength=size) >= 2, much


def patch(x: np.ndarray, sr: int, bad: np.ndarray) -> np.ndarray:
    """Replace the bad seconds with nearby good ones, cross-faded over 50 ms."""
    out = x.copy()
    good = np.flatnonzero(~bad[: len(x) // sr])
    f = sr // 20
    ramp = np.linspace(0, 1, f)
    for s in np.flatnonzero(bad[: len(x) // sr]):
        near = good[np.argsort(np.abs(good - s))[:12]]
        near = near[(near >= 1) & (near + 1 < len(x) // sr)]
        src = int(near[s % len(near)])
        a, n = s * sr, sr
        piece = x[src * sr - f:src * sr + n].astype(np.float64)
        lo = max(0, a - f)
        piece = piece[len(piece) - (a + n - lo):]
        if lo + f <= a + n and lo > 0:
            piece[:f] = piece[:f] * ramp + out[lo:lo + f] * (1 - ramp)
        out[lo:a + n] = np.clip(np.round(piece), -32768, 32767)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out", type=Path)
    ap.add_argument("wavs", nargs="+", type=Path)
    ap.add_argument("--from", dest="start", required=True, help="local time, YYYY-MM-DD HH:MM")
    ap.add_argument("--minutes", type=float, required=True)
    ap.add_argument("--cycle", type=float, required=True)
    ap.add_argument("--buzz", type=float, required=True, help="epoch seconds of the middle of one buzz")
    ap.add_argument("--keep", type=float, default=4.5, help="seconds left alone on each side of a buzz")
    a = ap.parse_args()
    t0 = dt.datetime.fromisoformat(a.start).timestamp()
    t1 = t0 + 60 * a.minutes
    parts, sr = [], None
    for p in sorted(a.wavs, key=lambda p: int(p.stem)):
        s = int(p.stem) / 1000
        if s >= t1 or s + 3600 < t0:
            continue
        sr, x = read(p)
        i, j = max(0, round((t0 - s) * sr)), min(len(x), round((t1 - s) * sr))
        if j > i:
            parts.append((s + i / sr, x[i:j]))
    if not parts:
        raise SystemExit("no audio in that range")
    for (s, x), (s2, _) in zip(parts, parts[1:], strict=False):
        if abs(s + len(x) / sr - s2) > 0.05:
            raise SystemExit(f"a gap in the recording at {dt.datetime.fromtimestamp(s2)}")
    start, x = parts[0][0], np.concatenate([p[1] for p in parts])
    bad, _ = standing_out(x, sr)
    bad = bad | np.roll(bad, 1) | np.roll(bad, -1)
    sec = start + np.arange(len(bad)) + 0.5
    on_buzz = np.abs((sec - a.buzz + a.cycle / 2) % a.cycle - a.cycle / 2) <= a.keep
    todo = bad & ~on_buzz
    y, replaced = patch(x, sr, todo), todo.copy()
    for _ in range(6):  # a borrowed second can stand out in its new place
        left, much = standing_out(y, sr)
        if not (left & ~on_buzz).any():
            break
        todo = todo | (left & ~on_buzz)
        replaced |= todo
        y = patch(x, sr, todo)
    left, much = standing_out(y, sr)
    a.out.mkdir(parents=True, exist_ok=True)
    n = 600 * sr
    for i in range(0, len(y), n):
        write(a.out / f"{round((start + i / sr) * 1000)}.wav", sr, y[i:i + n])
    much[len(y) // sr:] = 0
    top = np.sort(np.argsort(-much)[:60])
    write(a.out.parent / "check.wav", sr, np.concatenate([y[s * sr:(s + 1) * sr] for s in top]))
    print(json.dumps({"start": start, "seconds": len(y) / sr, "replaced_seconds": int(replaced.sum()),
                      "left_standing_out": int((left & ~on_buzz).sum()), "in_buzzes": int((left & on_buzz).sum())}))


if __name__ == "__main__":
    main()
