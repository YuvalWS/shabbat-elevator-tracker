"""Finding a faint elevator sound by its repetition.

`calibrate_features` looks for loud events first and asks if they repeat. A buzz heard through a
door can be 10 dB over the background in one or two 100 Hz bands: no single event stands out, but
it comes back every cycle, for hours. Here each band is searched for something that repeats:

1. `prepare`: 1 s steps; the median of all bands is taken off each band (speech, TV and bangs
   fill many bands at once and cancel out; a buzzer is a few narrow tones and stays), smoothed
   over about the length of a buzz, scaled to the band's own noise and clipped, so that one loud
   sound counts no more than one buzz.
2. `search`: the autocorrelation of each band, summed at 1, 2, 3... times every possible cycle.
3. `verify`: in how many rounds is the loudest moment of the round at the expected time? Also:
   steady timing, not a multiple of a shorter repetition (a fridge or a chirp every 10 s lines up
   at 120 s too), and not half or a third of the real cycle (other floors heard faintly).

The live side is `LiveScore` and `RoundTracker`: the same idea in dB, frame by frame (detector.smooth_seconds > 0).
"""

from __future__ import annotations

from dataclasses import dataclass
from math import comb

import numpy as np

from .features import FRAME_SECONDS

STEP = 1.0  # s
CLIP_DB = 20.0
MAX_OTHERS = 0.2  # other sounds over the live threshold per round, for single sounds to be trusted
REF_BANDS = slice(3, 40)  # 300-4000 Hz: the bands whose median stands for "the rest of the room"
# (smoothing s, minus the other bands)
VARIANTS = ((2.0, True), (5.0, True), (2.0, False), (5.0, False))
BEEPS = (5.0, True)  # also on the loudest moment of each second: beep, beep, beep
MIN_ROUNDS = 8
MIN_HITS = 6
MIN_HIT_FRACTION = 0.5
MIN_Z = 8.0
MAX_TERMS = 40  # repeats summed in the search
# over many rounds a fainter sound will do, if chance cannot explain how often it was heard
LONG_ROUNDS = 20
LONG_MIN_FRACTION = 0.3
LONG_MIN_Z = 10.0
LONG_CHANCE = 1e-8
SURE_Z = 12.0  # below these it is right most of the time: worth confirming on more audio
SURE_FRACTION = 0.7
MAX_STD = 1.5  # s, around a steady cycle
MAX_SHORT_REPEAT = 0.7
SEARCH_WINDOWS = (3600.0, 7200.0, None)  # the last hour, two hours, everything


def whiten(excess: np.ndarray) -> np.ndarray:
    """dB over the background, minus the median band of the same frame."""
    x = np.minimum(np.asarray(excess, np.float32), CLIP_DB)
    return x - np.median(x[:, REF_BANDS], axis=1, keepdims=True)


class Smoother:
    """Trailing mean over `seconds` of the whitened band score, across batches."""

    def __init__(self, seconds: float) -> None:
        self.n = max(1, int(round(seconds / FRAME_SECONDS)))
        self.delay = (self.n - 1) * FRAME_SECONDS / 2  # a trailing mean is this much late
        self.reset()

    def reset(self) -> None:
        self._tail = np.zeros(self.n - 1, np.float32)

    def push(self, v: np.ndarray) -> np.ndarray:
        x = np.concatenate([self._tail, v.astype(np.float32)])
        c = np.cumsum(np.concatenate([[0.0], x.astype(np.float64)]))
        self._tail = x[len(x) - (self.n - 1):] if self.n > 1 else x[:0]
        return ((c[self.n:] - c[:-self.n]) / self.n).astype(np.float32)


@dataclass
class Found:
    period: float
    band: int
    z: float
    rounds: int
    hits: int
    std: float
    short_repeat: float
    times: np.ndarray  # centre of the sound, of the rounds it was heard in
    smooth: float
    white: bool
    chance: float = 1.0  # of being heard this often by luck
    beeps: bool = False
    over_db: float = 0.0  # over that band's usual level

    @property
    def fraction(self) -> float:
        return self.hits / max(1, self.rounds)

    @property
    def ok(self) -> bool:
        if self.std > MAX_STD or self.short_repeat >= MAX_SHORT_REPEAT:
            return False
        if self.rounds >= LONG_ROUNDS and self.fraction >= LONG_MIN_FRACTION and self.z >= LONG_MIN_Z:
            if self.chance < LONG_CHANCE:
                return True
        return (self.rounds >= MIN_ROUNDS and self.hits >= MIN_HITS and self.fraction >= MIN_HIT_FRACTION
                and self.z >= MIN_Z)

    @property
    def sure(self) -> bool:
        return self.ok and self.z >= SURE_Z and self.fraction >= SURE_FRACTION

    def as_dict(self) -> dict:
        return {"period": round(self.period, 2), "band_hz": self.band * 100, "z": round(self.z, 1),
                "over_db": round(self.over_db, 1), "rounds": self.rounds, "hits": self.hits, "std": round(self.std, 2),
                "short_repeat": round(self.short_repeat, 2), "smooth": self.smooth, "beeps": self.beeps, "ok": bool(self.ok),
                "sure": bool(self.sure)}


def to_grid(times: np.ndarray, excess: np.ndarray) -> np.ndarray:
    """Means over STEP on a regular time grid from times[0]; 0 where there is no audio."""
    k = ((times - times[0]) / STEP).astype(np.int64)
    first = np.flatnonzero(np.diff(k, prepend=-1))
    y = np.zeros((int(k[-1]) + 1, excess.shape[1]), np.float32)
    n = np.diff(np.append(first, len(k)))
    s = np.add.reduceat(excess.astype(np.float32), first, axis=0)
    y[k[first]] = s / n[:, None]
    return y


def beep_grid(times: np.ndarray, excess: np.ndarray) -> np.ndarray:
    """Like `to_grid`, whitened, with the loudest 0.2 s of each second instead of the mean."""
    k = ((times - times[0]) / STEP).astype(np.int64)
    first = np.flatnonzero(np.diff(k, prepend=-1))
    y = np.zeros((int(k[-1]) + 1, excess.shape[1]), np.float32)
    for i in range(0, len(first), 3600):  # an hour at a time: a phone has little memory
        a = first[i]
        b = first[i + 3600] if i + 3600 < len(first) else len(k)
        y[k[first[i:i + 3600]]] = np.maximum.reduceat(_pairs(whiten(excess[a:b])), first[i:i + 3600] - a, axis=0)
    return y


def _pairs(x: np.ndarray) -> np.ndarray:
    """Mean of each frame and the one before."""
    return (x + np.concatenate([x[:1], x[:-1]])) / 2


def _box(y: np.ndarray, w: int) -> np.ndarray:
    n = len(y)
    c = np.zeros((n + 1, y.shape[1]))
    np.cumsum(y, axis=0, out=c[1:])
    i = np.arange(n)
    a, b = np.clip(i - w // 2, 0, n), np.clip(i - w // 2 + w, 0, n)
    return ((c[b] - c[a]) / (b - a)[:, None]).astype(np.float32)


def prepare(y: np.ndarray, smooth: float, white: bool) -> np.ndarray:
    y = np.minimum(y, CLIP_DB)
    if white:
        y = y - np.median(y[:, REF_BANDS], axis=1, keepdims=True)
    w = max(1, int(smooth / STEP))
    s = _box(y, w) - _box(y, w * 8)
    s -= np.median(s, axis=0)
    return np.clip(s / (np.median(np.abs(s), axis=0) * 1.48 + 0.15), -1, 5)


def _acf(s: np.ndarray) -> np.ndarray:
    n = len(s)
    size = 2 ** int(np.ceil(np.log2(2 * n)))
    z = (s - s.mean(axis=0)).astype(np.float32).T  # one band per row: contiguous for the FFT
    f = np.fft.rfft(z, size, axis=1)
    r = np.fft.irfft(f.real**2 + f.imag**2, size, axis=1)[:, :n].T
    return (r / np.maximum(r[0], 1e-9)).astype(np.float32)


def search(s: np.ndarray, lag_min: float, lag_max: float) -> list[tuple[float, float, int]]:
    """(z, period, band) of the best cycle of each of the strongest bands."""
    n = len(s)
    hi = min(lag_max, n * STEP / 3)
    if hi <= lag_min:
        return []
    r = _acf(s) * (n / np.sqrt(np.arange(n, 0, -1)))[:, None]
    periods = np.exp(np.arange(np.log(lag_min), np.log(hi), min(2.5e-4, 1.5 * STEP / (n * STEP))))
    terms = np.minimum((n * STEP * 0.8 / periods).astype(int), MAX_TERMS)
    acc = np.zeros((len(periods), s.shape[1]), np.float32)
    for k in range(1, terms.max() + 1):
        m = int(np.searchsorted(-terms, -k, side="right"))  # terms only falls as the period grows
        acc[:m] += r[np.round(periods[:m] * k / STEP).astype(int)]
    acc /= np.sqrt(terms)[:, None]
    acc -= np.median(acc, axis=0)
    z = acc / (1.48 * np.median(np.abs(acc), axis=0) + 1e-6)
    z[:, :2] = 0  # below 200 Hz: hum and rumble
    top = z.argmax(axis=0)
    best = z[top, np.arange(z.shape[1])]
    return [(float(best[b]), float(periods[top[b]]), int(b)) for b in np.argsort(-best)[:3]]


def _fold(v: np.ndarray, period: float) -> np.ndarray:
    m = int(period / STEP)
    k = np.minimum(((np.arange(len(v)) * STEP) % period / STEP).astype(np.int64), m - 1)
    return np.bincount(k, v, minlength=m) / np.maximum(np.bincount(k, minlength=m), 1)


def loudness(y: np.ndarray, band: int, smooth: float, white: bool) -> np.ndarray:
    """One band in dB, not clipped: to compare the moments of a round with each other."""
    v = y[:, band] - (np.median(y[:, REF_BANDS], axis=1) if white else 0)
    return _box(v[:, None], max(1, int(smooth / STEP)))[:, 0]


def verify(v: np.ndarray, db: np.ndarray, p0: float, band: int, z: float, smooth: float,
           white: bool) -> tuple[Found, np.ndarray, np.ndarray]:
    """Check one band's cycle round by round; also returns each round's level and whether it was
    heard. Several floors may be heard in a round: the two strongest positions are tried."""
    total = len(v) * STEP
    span = p0 * 6e-4 + 0.3
    best = (-9.0, p0, np.zeros(1))
    for p in np.arange(p0 - span, p0 + span, max(0.02, p0 / total)):
        f = _fold(v, p)
        if f.max() > best[0]:
            best = (float(f.max()), float(p), f)
    _, period, f = best
    first = int(f.argmax())
    away = np.abs((np.arange(len(f)) - first + len(f) // 2) % len(f) - len(f) // 2) > 8 / STEP
    phases = [first] + ([int(np.where(away, f, -9).argmax())] if away.any() else [])
    out = [_rounds(v, db, period, ph, span, band, z, smooth, white) for ph in phases]
    return max(out, key=lambda o: (o[0].hits, o[0].z))


def _rounds(v: np.ndarray, db: np.ndarray, period: float, phase: int, span: float, band: int, z: float,
            smooth: float, white: bool) -> tuple[Found, np.ndarray, np.ndarray]:
    n = len(v)
    total = n * STEP
    tol = int(3 / STEP)
    w = 2 * tol + 1
    m = int(period / STEP)
    margin = int(15 / STEP)  # the sound itself, and its neighbour
    peak = np.lib.stride_tricks.sliding_window_view(v + 1e-3 * db, w).max(axis=1)  # clipped; true loudness breaks ties
    loud = np.lib.stride_tricks.sliding_window_view(db, w).max(axis=1)
    p_on, level, pos = [], [], []
    for q in range(int((total / STEP - phase) // (period / STEP)) + 1):
        a = int(round(q * period / STEP + phase)) - tol
        if a < 0 or a + w > n:
            continue
        others = np.arange(a + margin, a + m - margin - w, w)
        if len(others) and others[-1] >= len(peak):
            others = others - m
        others = others[(others >= 0) & (others < len(peak))]
        p_on.append((1 + np.sum(peak[others] >= peak[a])) / (1 + len(others)) if len(others) else 1.0)
        level.append(loud[a])
        pos.append((a + int(v[a:a + w].argmax())) * STEP)
    # a round has only so many moments to compare with: in a short cycle "the loudest" is 1 in 10
    luck = max(0.05, 1.5 / (1 + max(1, (m - 2 * margin - w) // w)))
    hit = np.array(p_on) <= luck
    nr, nh = len(p_on), int(hit.sum())
    chance = float(sum(comb(nr, i) * luck**i * (1 - luck) ** (nr - i) for i in range(nh, nr + 1)))
    pos = np.array(pos)
    std = 99.0
    if hit.sum() >= 3:
        k = np.round((pos - pos[0]) / period)
        fit = np.polyfit(k[hit], pos[hit], 1)
        std = float(np.std(pos[hit] - np.polyval(fit, k[hit])))
        period = float(fit[0]) if abs(fit[0] - period) < span + 0.5 else period
    r = _acf(v[:, None])[:, 0]

    def strength(lag: float) -> float:
        ks = range(1, 1 + min(8, max(1, int(total * 0.6 / lag))))
        at = [int(round(lag * k / STEP)) for k in ks]
        return float(np.mean([r[max(0, i - 1):i + 2].max() for i in at]))

    short = max((strength(period / k) for k in range(2, 60) if 5 <= period / k < 90), default=0.0)
    found = Found(period, band, z, len(p_on), int(hit.sum()), std, short / max(strength(period), 1e-6),
                  pos[hit] if len(pos) else pos, smooth, white, chance)
    return found, np.array(level), hit


def _uneven(level: np.ndarray, hit: np.ndarray, k: int) -> bool:
    """Do the rounds alternate (every k-th much louder)? Then the real cycle is k times longer."""
    if len(level) < 3 * k:
        return False
    share = np.array([hit[i::k].mean() for i in range(k)])
    first = int(share.argmax())
    if share[first] >= 0.85 and np.delete(share, first).max() <= 0.5:
        return True  # heard every k-th time, hardly ever between
    groups = [level[i::k] for i in range(k)]
    med = np.array([np.median(g) for g in groups])
    top = int(med.argmax())
    rest = np.concatenate([g for i, g in enumerate(groups) if i != top])
    usual = max(float(np.median(rest)), 0)
    apart = float(np.mean(groups[top][:, None] > rest[None, :]))
    spread = 1.48 * max(float(np.median(np.abs(g - np.median(g)))) for g in (groups[top], rest))
    if len(groups[top]) >= 6 and apart >= 0.85 and med[top] >= usual + max(0.7, 0.12 * usual, 2.5 * spread):
        return True  # only a little louder, but every time (one bang in the room aside)
    return len(groups[top]) >= 4 and med[top] >= 0.5 + 1.4 * usual and apart >= 0.9


def _between(v: np.ndarray, period: float, k: int) -> float:
    """How strongly the sound also repeats between the multiples of the period (at 1/k, 2/k...)."""
    r = _acf(v[:, None])[:, 0]

    def at(q: float) -> float:
        i = int(round(q * period / STEP))
        return float(r[max(0, i - 1):i + 2].max()) if i + 2 < 0.7 * len(r) else np.nan

    whole = np.nanmean([at(q) for q in range(1, 5)])
    parts = np.nanmean([at(q / k) for q in range(1, 4 * k) if q % k])
    return float(parts / max(whole, 1e-6))


def _best_multiple(v, db, p, b, z, smooth, white, lag_min, lag_max) -> Found:
    """The cycle itself, not a fraction or a multiple of it that also lines up."""
    f, level, hit = verify(v, db, p, b, z, smooth, white)
    for k in (5, 4, 3, 2):  # shorter, if every one of its rounds is there too
        if p / k >= lag_min:
            g, lv, h = verify(v, db, p / k, b, z, smooth, white)
            if g.ok and g.fraction >= 0.8 * f.fraction and not any(_uneven(lv, h, j) for j in (2, 3)):
                return g
            if _between(v, p, k) >= 0.6 and not any(_uneven(lv, h, j) for j in (2, 3)):
                f.short_repeat = 9.0  # the shorter cycle is there, only not clear enough yet
                return f
    for k in (2, 3, 4, 5):
        if f.period * k <= lag_max and _uneven(level, hit, k):
            return verify(v, db, f.period * k, b, z, smooth, white)[0]
    return f


def find_cycle(times: np.ndarray, excess: np.ndarray, lag_min: float = 90, lag_max: float = 1800,
               ) -> tuple[Found | None, list[dict]]:
    """The faint sound that repeats, or None; and what was tried (for the report)."""
    tried: list[dict] = []
    passed: list[Found] = []
    done = set()
    for window in SEARCH_WINDOWS:
        a = 0 if window is None else int(np.searchsorted(times, times[-1] - window))
        if a in done or times[-1] - times[a] < 1800:
            continue
        done.add(a)
        y = to_grid(times[a:], excess[a:])
        looks = [(y, smooth, white, False) for smooth, white in VARIANTS]
        looks.append((beep_grid(times[a:], excess[a:]), *BEEPS, True))
        for y, smooth, white, beeps in looks:
            s = prepare(y, smooth, white and not beeps)  # the beep grid is whitened already
            seen: list[float] = []
            for z, p, b in search(s, lag_min, lag_max):
                if any(abs(p - q) < 1 for q in seen):
                    continue
                seen.append(p)
                db = loudness(y, b, smooth, white and not beeps)
                f = _best_multiple(s[:, b], db, p, b, z, smooth, white, lag_min, lag_max)
                f.times = f.times + times[a]
                f.beeps = beeps
                at = np.clip(((f.times - times[a]) / STEP).astype(int), 0, len(db) - 1)
                f.over_db = float(np.median(db[at]) - np.median(db)) if len(at) else 0.0
                tried.append({"window_h": round((times[-1] - times[a]) / 3600, 2), "minus_room": white, **f.as_dict()})
                if f.ok:
                    passed.append(f)
        if passed:
            break
    if not passed:
        return None, tried
    # the loudest of those heard about as regularly as the best: the buzz, not a side effect of it
    def regular(f: Found) -> float:
        return f.fraction * np.sqrt(f.hits)

    most = max(regular(f) for f in passed)
    best = max((f for f in passed if regular(f) >= 0.8 * most), key=lambda f: f.over_db)
    # a sound of another floor half way round makes half the cycle look right too: the longer
    # cycle wins when nearly every one of its rounds was heard
    for f in passed:
        k = round(f.period / best.period)
        if 2 <= k <= 5 and abs(f.period - k * best.period) < 2 and f.fraction >= max(0.85, best.fraction + 0.1):
            best = f
    return best, tried


class LiveScore:
    """The score of `detector.smooth_seconds` mode: the band's mean (less the rest of the room),
    averaged over about the length of the buzz. Times are `delay` seconds before the frame's."""

    def __init__(self, bands: np.ndarray, seconds: float, minus_room: bool, beeps: bool = False) -> None:
        self.bands = bands
        self.minus_room = minus_room
        self.mean = Smoother(seconds)
        self.beeps = beeps
        self.delay = self.mean.delay + (0.5 if beeps else 0.0)
        self.reset()

    def reset(self) -> None:
        self.mean.reset()
        self._before = np.zeros(10, np.float32)

    def push(self, excess: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        x = whiten(excess) if self.minus_room else np.minimum(excess, CLIP_DB)
        v = x[:, self.bands].mean(axis=1)
        if self.beeps and len(v):  # the loudest 0.2 s of the last second
            v = np.concatenate([self._before, v])
            self._before = v[-10:]
            v = np.lib.stride_tricks.sliding_window_view((v[1:] + v[:-1]) / 2, 10).max(axis=1)
        return self.mean.push(v), x


def _loudest(x: np.ndarray) -> np.ndarray:
    """Running maximum over a second (per band) of 0.2 s means."""
    p = _pairs(x)
    pad = np.pad(p, ((5, 4), (0, 0)), mode="edge")
    return np.lib.stride_tricks.sliding_window_view(pad, 10, axis=0).max(axis=-1)


def tune(times: np.ndarray, excess: np.ndarray, f: Found) -> dict:
    """The live detector settings for a found sound: its bands, length and level."""
    x = whiten(excess) if f.white else np.minimum(excess, CLIP_DB).astype(np.float32)
    half = 15.0
    n = int(2 * half / FRAME_SECONDS)
    i0 = np.searchsorted(times, f.times - half)
    prof = np.mean([x[i:i + n] for i in i0 if i + n <= len(x)], axis=0)  # (frames, bands) around the sound
    base = np.median(prof, axis=0)
    mid = slice(n // 2 - 50, n // 2 + 50)
    kernel = np.ones(20) / 20
    contrast = np.array([np.convolve(prof[:, b] - base[b], kernel, "same")[mid].max() for b in range(prof.shape[1])])
    lo = hi = f.band
    while lo > 2 and contrast[lo - 1] >= 0.5 * contrast[f.band]:
        lo -= 1
    while hi + 1 < min(len(contrast), 40) and contrast[hi + 1] >= 0.5 * contrast[f.band]:
        hi += 1
    if f.beeps:  # the length of the whole train
        prof = np.mean([_loudest(x[i:i + n]) for i in i0 if i + n <= len(x)], axis=0)
        base = np.median(prof, axis=0)
    line = np.convolve(prof[:, lo:hi + 1].mean(axis=1) - base[lo:hi + 1].mean(), np.ones(10) / 10, "same")
    top = n // 2 - 50 + int(line[mid].argmax())
    a = b = top
    while a > 0 and line[a - 1] > 0.5 * line[top]:
        a -= 1
    while b + 1 < n and line[b + 1] > 0.5 * line[top]:
        b += 1
    length = (b - a + 1) * FRAME_SECONDS
    smooth = round(float(np.clip(length, 1.5, 8)), 1)
    live = LiveScore(np.arange(lo, hi + 1), smooth, f.white, f.beeps)
    score, _ = live.push(excess)
    at = times - live.delay
    peaks = []
    for t in f.times:
        i, j = np.searchsorted(at, [t - 5, t + 5])
        if j > i:
            peaks.append(float(score[i:j].max()))
    level = float(np.median(peaks))
    usual = float(np.median(score))
    thr = round(usual + max(1.5, 0.6 * (level - usual)), 1)
    release = round(usual + 0.6 * (thr - usual), 1)
    # how often does something else in this home reach the threshold?
    up = at[1:][(score[1:] >= thr) & (score[:-1] < thr)]
    off = np.abs((up - f.times[0] + f.period / 2) % f.period - f.period / 2) > 10
    others = float(off.sum() * f.period / max(f.period, times[-1] - times[0]))
    return {"band_hz": [lo * 100, (hi + 1) * 100], "smooth_seconds": smooth, "minus_room": f.white, "beeps": f.beeps,
            "threshold_db": thr, "release_db": release, "min_event_seconds": round(0.3 * smooth, 1),
            "rounds_only": others > MAX_OTHERS, "others_per_round": round(others, 2),
            "level_db": round(level, 1), "length": round(length, 1)}


class RoundTracker:
    """Where in the round the known sound is, from the last rounds together. One faint buzz may be
    missed or drowned out; eight rounds laid on top of each other still show it.

    `push` keeps the live score at 1 s steps. `locate` folds it on the cycle and returns the time
    of the last round it was heard in, or None if no moment of the round stands out."""

    ROUNDS = 8
    LOUD_DB = 3.5
    EVERY = 30.0  # s between looks

    def __init__(self, smooth: float, keep_seconds: float = 8 * 1800 + 60) -> None:
        self.smooth = smooth
        self.keep = int(keep_seconds)
        self._sec: list[int] = []
        self._val: list[float] = []
        self._cur: list[float] = []
        self._last = -1e18
        self._room: dict[int, float] = {}  # how loud the room is (median band, dB over background)

    def push(self, times: np.ndarray, score: np.ndarray) -> None:
        sec = np.floor(times).astype(np.int64)
        for s in np.unique(sec):
            v = score[sec == s]
            if self._sec and self._sec[-1] == int(s):
                self._cur.extend(v.tolist())
                self._val[-1] = float(np.mean(self._cur))
            else:
                self._cur = v.tolist()
                self._sec.append(int(s))
                self._val.append(float(np.mean(v)))
        if len(self._sec) > self.keep + 600:
            del self._sec[:-self.keep], self._val[:-self.keep]

    def push_room(self, times: np.ndarray, excess: np.ndarray) -> None:
        room = np.median(np.minimum(excess[:, REF_BANDS], CLIP_DB), axis=1)
        sec = np.floor(times).astype(np.int64)
        for s in np.unique(sec):
            self._room[int(s)] = max(self._room.get(int(s), 0.0), float(room[sec == s].mean()))
        if len(self._room) > 7200:
            for s in sorted(self._room)[:-3600]:
                del self._room[s]

    def audible(self, t: float) -> bool:
        """Could a faint buzz have been heard around t, or was the room too loud?"""
        v = [self._room[s] for s in range(int(t) - 5, int(t) + 15) if s in self._room]
        return not v or float(np.mean(v)) < self.LOUD_DB

    def due(self, now: float) -> bool:
        if now - self._last < self.EVERY:
            return False
        self._last = now
        return True

    def locate(self, cycle: float) -> dict | None:
        if not self._sec:
            return None
        end = self._sec[-1]
        n = int(self.ROUNDS * cycle)
        sec = np.asarray(self._sec[-n:], np.int64)
        val = np.asarray(self._val[-n:], np.float32)
        ok = sec > end - n
        x = np.zeros(n, np.float32)
        x[sec[ok] - (end - n) - 1] = val[ok]
        have = np.zeros(n, bool)
        have[sec[ok] - (end - n) - 1] = True
        if have.sum() < 4 * cycle:
            return None
        s = x - _box(x[:, None], max(20, int(8 * self.smooth)))[:, 0]
        mid = np.median(s[have])
        s = np.clip((s - mid) / (1.48 * np.median(np.abs(s[have] - mid)) + 0.15), -1, 5) * have
        # rounds counted back from the end; the cycle is known, so only the position is open
        best = None
        m = int(cycle)
        for c in (cycle - 0.4, cycle, cycle + 0.4):
            back = np.arange(n)[::-1]  # s before the end
            rnd = np.floor(back / c).astype(int)
            pos = np.minimum((back - rnd * c).astype(int), m - 1)
            use = have & (rnd < self.ROUNDS)
            f = np.bincount(pos[use], s[use], minlength=m) / np.maximum(np.bincount(pos[use], minlength=m), 1)
            f = np.convolve(np.concatenate([f[-1:], f, f[:1]]), np.ones(3) / 3, "valid")
            if best is None or f.max() > best[0].max():
                best = (f, c)
        f, c = best
        p = int(f.argmax())
        away = np.abs((np.arange(m) - p + m // 2) % m - m // 2) > max(8, 2 * self.smooth)
        noise = 1.48 * float(np.median(np.abs(f - np.median(f)))) + 0.05
        z = float((f[p] - np.median(f)) / noise)
        second = float((np.where(away, f, -9).max() - np.median(f)) / noise)
        heard, rounds = [], 0
        for q in range(self.ROUNDS):
            i = n - 1 - int(round(p + q * c))
            if i - 3 < 0 or not have[max(0, i - 3):i + 4].any():
                continue
            rounds += 1
            a, b = max(0, i - 3), min(n, i + 4)
            lo, hi = max(0, i - m // 2), min(n, i + m // 2)
            level = s[a:b].max()
            if level > 1 and np.mean(s[lo:hi][have[lo:hi]] >= level) < 0.05:
                heard.append(q)
        if z < 6 or z < 1.35 * second or len(heard) < 4 or len(heard) < 0.5 * rounds or heard[0] > 2:
            return None
        t = end - p - heard[0] * c + 0.5  # middle of the sound
        return {"onset": float(t - 0.4 * self.smooth), "heard": len(heard), "rounds": rounds, "z": round(z, 1)}
