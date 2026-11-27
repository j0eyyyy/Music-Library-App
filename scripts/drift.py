#!/usr/bin/env python3
"""
drift.py -- how steady is the tempo? Detection only: the audio is only read, never changed.

    python scripts/drift.py "<file>" ["<file>" ...]     # analyse and print the result

How it works, in plain terms:
  1. Decode the file to mono at 22.05 kHz (ffmpeg, into memory -- nothing is written).
  2. Build an "onset" curve: how much new sound starts at each moment (every 5.8 ms).
  3. Find the tempo, then cut the track into 4-bar windows, one bar apart.
  4. For each window, line its rhythm pattern (kick, snare, hats...) up against the
     track's average bar pattern. That says how early or late that part of the track
     sits, to about a millisecond.
  5. Draw ONE straight, fixed beatgrid through the whole track (what rekordbox does with
     a fixed grid) and measure how far each part of the music is from it.
     A track made in a DAW sits on that line all the way. Live drums, an old tape
     edit or a turntable rip wander off it.

Main numbers:
  grid_off_ms   how far a single fixed grid ends up from the beat (95% of the track is
                closer than this). Under ~10 ms you won't hear it; 25 ms+ flams when mixing.
  jitter_ms     beat-to-beat looseness (live / humanised playing), separate from slow drift.
  bpm_min/max   slowest and fastest 8-bar stretch.
  jumps         places where the beat suddenly shifts (a tape edit, or a skip in a rip).

Classes: steady / slight / drifting / no clear beat (thresholds: config.json -> "drift").

Needs numpy and ffmpeg.
"""
import json
import subprocess
import sys

import numpy as np

DRIFT_VERSION = 2

SR = 22050
HOP = 128                 # 5.8 ms per onset frame
NFFT = 1024
FPS = SR / HOP
N_BANDS = 48
WIN_BARS = 4              # each measurement looks at 4 bars, one bar apart
MIN_CORR = 0.45           # windows that match the track's pattern worse than this are skipped

DEFAULTS = {
    "steady_ms": 10,          # grid_off_ms at or under this -> steady
    "drifting_ms": 25,        # over this -> drifting (between the two -> slight)
    "loose_jitter_ms": 8,     # beat-to-beat wobble over this -> noted as "loose / live feel"
    "min_bpm": 70,
    "max_bpm": 180,
    "max_minutes": 20,        # only the first N minutes of very long files are analysed
}


def mmss(sec):
    sec = int(round(max(0, sec)))
    return f"{sec // 60}:{sec % 60:02d}"


# --------------------------------------------------------------------------
# Audio -> onset curve
# --------------------------------------------------------------------------

def decode_mono(path, max_minutes):
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", path,
           "-map", "0:a:0", "-t", str(int(max_minutes * 60)),
           "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0 and len(r.stdout) < SR * 4 * 30:
        err = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise RuntimeError("ffmpeg couldn't decode the file: " + (err[0] if err else f"exit code {r.returncode}"))
    return np.frombuffer(r.stdout, dtype="<f4")


def _filterbank():
    freqs = np.fft.rfftfreq(NFFT, 1.0 / SR)
    edges = np.geomspace(30, 8000, N_BANDS + 1)
    fb = np.zeros((len(freqs), N_BANDS), np.float32)
    for b in range(N_BANDS):
        sel = np.flatnonzero((freqs >= edges[b]) & (freqs < edges[b + 1]))
        if sel.size == 0:
            sel = np.array([np.argmin(np.abs(freqs - (edges[b] + edges[b + 1]) / 2))])
        fb[sel, b] = 1.0 / sel.size
    return fb


def onset_curve(x):
    """Spectral flux on 48 log-spaced bands, one value per HOP samples, normalised."""
    if len(x) < NFFT * 4:
        return np.zeros(0)
    frames = np.lib.stride_tricks.sliding_window_view(x, NFFT)[::HOP]
    win = np.hanning(NFFT).astype(np.float32)
    fb = _filterbank()
    bands = np.empty((frames.shape[0], N_BANDS), np.float32)
    step = 4096
    for i in range(0, frames.shape[0], step):
        mag = np.abs(np.fft.rfft(frames[i:i + step] * win, axis=1)).astype(np.float32)
        bands[i:i + step] = mag @ fb
    logb = np.log1p(1000.0 * bands)
    flux = np.maximum(0.0, np.diff(logb, axis=0)).sum(axis=1)
    flux = np.concatenate([[0.0], flux]).astype(np.float64)
    k = int(FPS * 0.4) | 1                    # take away slow loudness changes, keep the hits
    flux = np.maximum(flux - np.convolve(flux, np.ones(k) / k, mode="same"), 0.0)
    sd = flux.std()
    return flux / sd if sd > 0 else flux


# --------------------------------------------------------------------------
# Tempo
# --------------------------------------------------------------------------

def _autocorr(o):
    oo = o - o.mean()
    n = len(oo)
    nf = 1 << int(np.ceil(np.log2(2 * n)))
    f = np.fft.rfft(oo, nf)
    ac = np.fft.irfft(f * np.conj(f), nf)[:n]
    return ac / ac[0] if ac[0] > 0 else ac


def _peak(y, i):
    """Sub-sample position of the peak at index i (parabola through 3 points)."""
    if 0 < i < len(y) - 1:
        a, b, c = y[i - 1], y[i], y[i + 1]
        d = a - 2 * b + c
        if d < 0:
            return i + 0.5 * (a - c) / d
    return float(i)


def estimate_tempo(o, min_bpm, max_bpm):
    ac = _autocorr(o)
    n = len(ac)
    idx = np.arange(n)
    lags = np.arange(int(60 * FPS / max_bpm), int(60 * FPS / min_bpm) + 1)
    # a real beat also repeats every 2 beats and every bar
    sc = np.interp(lags, idx, ac) + 0.5 * np.interp(2 * lags, idx, ac) + 0.5 * np.interp(4 * lags, idx, ac)
    bpms = 60 * FPS / lags
    sc = sc * np.exp(-0.5 * (np.log2(bpms / 125.0) / 0.7) ** 2)   # mild preference for 90-175
    i = int(np.argmax(sc))
    lag = _peak(ac, int(lags[i]))
    if 4 * lag < n - 2:                                             # sharpen using the bar lag
        bar = _peak(ac, int(round(4 * lag))) / 4
        if abs(bar - lag) < 1:
            lag = bar
    return 60 * FPS / lag, float(ac[int(lags[i])])


# --------------------------------------------------------------------------
# Phase tracking: where each bar sits against one fixed grid
# --------------------------------------------------------------------------

def _fold(o, start, P, nb, bars):
    """Average bar pattern of `bars` bars starting at frame `start` (bar = P frames, nb bins)."""
    pos = start + np.arange(bars)[:, None] * P + np.arange(nb)[None, :] * (P / nb)
    v = np.interp(pos.ravel(), np.arange(len(o)), o, left=0, right=0).reshape(bars, nb)
    return v.mean(axis=0)


def _match(h, tmpl, pred=None):
    """Circular cross-correlation: how many bins h is shifted vs tmpl, and how well it matches."""
    a, b = h - h.mean(), tmpl - tmpl.mean()
    na, nb_ = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb_ == 0:
        return 0.0, 0.0
    c = np.fft.irfft(np.fft.rfft(a) * np.conj(np.fft.rfft(b)), len(a)) / (na * nb_)
    N = len(c)
    i = int(np.argmax(c))
    if pred is not None:   # stay with the previous bar's position unless that match is poor
        d = ((np.arange(N) - pred + N / 2) % N) - N / 2
        near = np.abs(d) < N / 16
        if near.any():
            j = int(np.flatnonzero(near)[np.argmax(c[near])])
            if c[j] >= 0.3 * c[i] and c[j] > 0.2:
                i = j
    cc = np.concatenate([c[-1:], c, c[:1]])
    return _peak(cc, i + 1) - 1, float(c[i])


def _robust_line(x, y, k=2.0):
    w = np.ones(len(x))
    A = np.polyfit(x, y, 1)
    for _ in range(8):
        A = np.polyfit(x, y, 1, w=np.sqrt(w))
        r = y - np.polyval(A, x)
        s = 1.4826 * np.median(np.abs(r - np.median(r))) + 1e-6
        w = np.minimum(1.0, k * s / np.maximum(np.abs(r), 1e-9))
    return A


def phase_track(o, bpm):
    P = 4 * 60 * FPS / bpm              # frames per bar
    nb = int(round(P))
    nbars = int((len(o) - 1) // P)
    if nbars < WIN_BARS + 8:
        return None
    starts = np.arange(0, nbars - WIN_BARS + 1)
    tmpl = _fold(o, 0, P, nb, nbars)
    for it in range(4):
        thr = 0.25 if it == 0 else MIN_CORR   # first pass: the starting template is blurry
        P_used = P
        sh, co, prev = [], [], None
        for k in starts:
            s, c = _match(_fold(o, k * P, P, nb, WIN_BARS), tmpl, prev)
            if prev is not None:
                s = prev + ((s - prev + nb / 2) % nb) - nb / 2
            sh.append(s)
            co.append(c)
            if c > thr:
                prev = s
        sh, co = np.array(sh), np.array(co)
        good = co > thr
        if good.sum() < 8:
            return None
        A = _robust_line(starts[good], sh[good])
        P = P + A[0] * P / nb           # refine the tempo from the slope
        res = sh - np.polyval(A, starts)
        acc = np.zeros(nb)               # sharper template: average of the aligned windows
        for k, r, g in zip(starts, res, good):
            if g:
                acc += _fold(o, k * P + r * P / nb, P, nb, WIN_BARS)
        tmpl = acc / good.sum()
    ms = (P_used / nb) / FPS * 1000.0         # one bin in ms
    # where the beats sit inside the template bar (strongest 4-beat comb)
    comb = sum(np.roll(tmpl, -int(round(b * nb / 4))) for b in range(4))
    beat0 = _peak(np.concatenate([comb[-1:], comb, comb[:1]]), int(np.argmax(comb)) + 1) - 1
    return {"P": P_used, "starts": starts, "shift_ms": sh * ms, "corr": co, "good": good,
            "beat0": beat0 * P_used / nb}


def _fix_jumps(t, y, beat_ms):
    """
    Sudden shifts between neighbouring bars can't be tempo drift (that would be a >2% tempo
    change inside one bar). A shift of a whole quarter/half beat is the measurement
    snapping to the off-beat or the hi-hats, so it's quietly undone. Any other sudden
    shift is reported as a jump (a tape edit, or a skip in a rip) and also undone, so
    the drift either side is measured properly.
    """
    y = y.copy()
    jumps = []
    q = beat_ms / 4
    for i in range(1, len(y)):
        d = y[i] - y[i - 1]
        if abs(d) > 40:
            k = round(d / q)
            if k and abs(d - k * q) < 0.15 * q:
                y[i:] -= k * q
            else:
                y[i:] -= d
                jumps.append({"at": round(float(t[i]), 1), "ms": round(float(d), 0)})
    return y, jumps


def _jitter(o, P, beat0, offset_frames):
    """Beat-to-beat looseness: spread of each beat's hit around the drift-following grid."""
    T = P / 4
    w = int(0.035 * FPS)
    sm = np.convolve(o, [0.25, 0.5, 0.25], mode="same")
    nbars = int((len(o) - 1) // P)
    devs = []
    for bar in range(nbars):
        for b in range(4):
            c = bar * P + beat0 + b * T + offset_frames(bar + b / 4)
            ci = int(round(c))
            if ci - w < 1 or ci + w >= len(sm) - 1:
                continue
            seg = sm[ci - w:ci + w + 1]
            j = int(np.argmax(seg))
            if seg[j] < 2.0 or j in (0, len(seg) - 1):     # no clear hit on this beat
                continue
            devs.append(_peak(sm, ci - w + j) - c)
    if len(devs) < 32:
        return None
    devs = np.array(devs) / FPS * 1000
    return float(1.4826 * np.median(np.abs(devs - np.median(devs))))


# --------------------------------------------------------------------------
# The analysis
# --------------------------------------------------------------------------

def analyse(path, cfg=None, x=None):
    c = dict(DEFAULTS)
    c.update(cfg or {})
    res = {"drift_version": DRIFT_VERSION}
    if x is None:
        x = decode_mono(path, c["max_minutes"])
    if len(x) < SR * 30:
        res.update(drift_class="no clear beat", note="less than 30 s of audio")
        return res
    o = onset_curve(x)
    bpm0, ac_peak = estimate_tempo(o, c["min_bpm"], c["max_bpm"])
    pt = phase_track(o, bpm0)
    if pt is None or ac_peak < 0.1:
        res.update(drift_class="no clear beat", bpm=round(bpm0, 2),
                   note="no steady beat to measure (beatless, very broken, or mostly ambient)")
        return res

    P, starts, good = pt["P"], pt["starts"], pt["good"]
    bpm = 4 * 60 * FPS / P
    beat_ms = 60000.0 / bpm
    half = WIN_BARS / 2 * P / FPS
    t_all = (starts + WIN_BARS / 2) * P / FPS             # window centre, seconds
    clarity = float(np.median(pt["corr"]))
    if good.mean() < 0.4:
        res.update(drift_class="no clear beat", bpm=round(bpm, 2), clarity=round(clarity, 2),
                   note="the beat is only clear in a small part of the track")
        return res

    t = t_all[good]
    y, jumps = _fix_jumps(t, pt["shift_ms"][good], beat_ms)
    A = _robust_line(t, y)
    r = y - np.polyval(A, t)                               # ms away from one fixed grid
    bpm = bpm / (1 + A[0] / 1000.0)                        # slope (ms per s) -> tempo correction
    r = r - np.median(r)

    grid_off = float(np.percentile(np.abs(r), 95))
    grid_max = float(np.max(np.abs(r)))

    # Tempo per 8-bar stretch (consecutive measured bars only)
    local = []
    for i in range(0, len(t) - 8, 4):
        tt, yy = t[i:i + 8], y[i:i + 8]
        if tt[-1] - tt[0] < 7 * 4 * beat_ms / 1000 * 1.2:
            sl = np.polyfit(tt, yy, 1)[0]
            local.append((float(tt[0]), bpm / (1 + sl / 1000.0)))
    bvals = np.array([b for _, b in local]) if local else np.array([bpm])

    # Jitter: the grid that follows the drift (bar number -> offset in frames)
    bars_good = starts[good] + WIN_BARS / 2
    follow = pt["shift_ms"][good] / 1000 * FPS
    jitter = _jitter(o, P, pt["beat0"], lambda bar: float(np.interp(bar, bars_good, follow)))

    # Where it drifts
    lim = c["steady_ms"]
    regions = []
    off = np.abs(r) > lim
    i = 0
    while i < len(off):
        if off[i]:
            j = i
            while j + 1 < len(off) and off[j + 1]:
                j += 1
            if j - i >= 1:                                    # at least 2 bars in a row
                k = i + int(np.argmax(np.abs(r[i:j + 1])))
                regions.append({"start": round(float(t[i] - half), 1), "end": round(float(t[j] + half), 1),
                                "peak_ms": round(float(abs(r[k])), 1),
                                "dir": "late" if r[k] > 0 else "early"})
            i = j + 1
        else:
            i += 1

    cls = "steady" if grid_off <= c["steady_ms"] else ("slight" if grid_off <= c["drifting_ms"] else "drifting")
    notes = []
    if regions and cls != "steady":
        notes.append("off a fixed grid at " + ", ".join(
            f"{mmss(g['start'])}-{mmss(g['end'])} ({g['peak_ms']:.0f} ms {g['dir']})" for g in regions[:5])
            + (f" +{len(regions) - 5} more" if len(regions) > 5 else ""))
    if jumps:
        notes.append("beat jumps at " + ", ".join(f"{mmss(j['at'])} ({j['ms']:+.0f} ms)" for j in jumps[:4])
                     + " - possible edit or skip, check by ear")
    if jitter is not None and jitter > c["loose_jitter_ms"]:
        notes.append(f"loose / live feel (hits wobble ~{jitter:.0f} ms)")
    if bvals.max() - bvals.min() > 0.01 * bpm:
        notes.append(f"tempo moves {bvals.min():.1f}-{bvals.max():.1f} BPM")
    if cls == "steady" and not notes:
        notes.append("locked to one tempo")

    step = max(1, int(np.ceil(len(t) / 240)))
    res.update({
        "bpm": round(float(bpm), 2),
        "drift_class": cls,
        "grid_off_ms": round(grid_off, 1),
        "grid_max_ms": round(grid_max, 1),
        "jitter_ms": round(jitter, 1) if jitter is not None else None,
        "bpm_min": round(float(bvals.min()), 2),
        "bpm_max": round(float(bvals.max()), 2),
        "clarity": round(clarity, 2),
        "measured_bars": int(good.sum()),
        "jumps": jumps,
        "regions": regions,
        "curve": [[round(float(t[k]), 1), round(float(r[k]), 1)] for k in range(0, len(t), step)],
        "bpm_curve": [[round(s, 1), round(b, 2)] for s, b in local],
        "note": "; ".join(notes),
    })
    return res


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit('Usage: python scripts/drift.py "<audio file>" ["<audio file>" ...]')
    for p in sys.argv[1:]:
        r = analyse(p)
        print(p)
        print(json.dumps({k: v for k, v in r.items() if k not in ("curve", "bpm_curve", "regions")}, indent=2))
