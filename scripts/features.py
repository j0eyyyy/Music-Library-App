"""
features.py -- the extra things measured per track. Read-only: files are only decoded, never changed.

  key           Camelot key (detected; a key tag in the file wins, see scan.py)
  energy        1-10, Mixed In Key style: loudness + how busy + how bright
  first beat, first downbeat, intro and outro length (bars + seconds): mix-in / mix-out room,
                and memory cues in the rekordbox export
  vocal         "vocal" / "instrumental" / "unsure": a rough guess, not a vocal detector
  waveform      ~300 points of low / mid / high energy for the app's mini waveform
  fingerprint   Chromaprint (fpcalc), for finding duplicates later, even across formats

Everything here is a measurement on the decoded audio. Intro/outro and vocal are best guesses:
treat them as hints, not facts.
"""
import json
import shutil
import subprocess

import numpy as np

import drift
import key as keymod

FEATURES_VERSION = 2   # 2: key detection without the pitch-class bias
SR = drift.SR
FPS = drift.FPS


def _norm01(v, lo, hi):
    return float(min(1.0, max(0.0, (v - lo) / (hi - lo))))


def fingerprint(path, seconds=120):
    """Chromaprint fingerprint via fpcalc (brew install chromaprint). None if fpcalc is missing."""
    if not shutil.which("fpcalc"):
        return None, None
    try:
        r = subprocess.run(["fpcalc", "-json", "-length", str(seconds), path],
                           capture_output=True, text=True, timeout=120)
        d = json.loads(r.stdout or "{}")
        return d.get("fingerprint"), d.get("duration")
    except Exception:  # noqa: BLE001
        return None, None


def waveform_and_bands(x, points=300):
    """[[low, mid, high], ...] 0-255 per point, plus overall brightness (share of energy > 4 kHz)."""
    n = 2048
    if len(x) < n * 8:
        return [], 0.0
    frames = np.lib.stride_tricks.sliding_window_view(x, n)[::n]
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    lo, mi, hi = freqs < 250, (freqs >= 250) & (freqs < 4000), freqs >= 4000
    win = np.hanning(n).astype(np.float32)
    bands = []
    for i in range(0, frames.shape[0], 512):
        p = np.abs(np.fft.rfft(frames[i:i + 512] * win, axis=1)) ** 2
        bands.append(np.stack([p[:, lo].sum(1), p[:, mi].sum(1), p[:, hi].sum(1)], axis=1))
    b = np.concatenate(bands)
    bright = float(b[:, 2].sum() / (b.sum() + 1e-12))
    edges = np.linspace(0, len(b), points + 1).astype(int)
    agg = np.array([b[edges[k]:max(edges[k] + 1, edges[k + 1])].mean(axis=0) for k in range(points)])
    amp = np.sqrt(agg)
    amp = amp / (amp.max(axis=0, keepdims=True) + 1e-12)
    return (np.round(amp * 255).astype(int)).tolist(), bright


def vocal_guess(x):
    """
    Voices glide between notes and sit off the exact semitone; synths and samples mostly sit on it.
    Score = share of strong spectral peaks (200 Hz - 2 kHz) more than 30 cents off the track's tuning.
    """
    n, hop = 4096, 2048
    if len(x) < n * 8:
        return None, None
    frames = np.lib.stride_tricks.sliding_window_view(x, n)[::hop * 4]   # ~2.7 frames/s is plenty
    win = np.hanning(n).astype(np.float32)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    band = np.flatnonzero((freqs >= 200) & (freqs <= 2000))
    devs = []
    for fr in frames:
        mag = np.abs(np.fft.rfft(fr * win))
        m = mag[band]
        if m.max() <= 0:
            continue
        pk = np.flatnonzero((m[1:-1] > m[:-2]) & (m[1:-1] >= m[2:]) & (m[1:-1] > 0.25 * m.max())) + 1
        pk = pk[np.argsort(m[pk])[::-1][:6]]
        for j in pk:
            a, b, c = np.log(m[j - 1] + 1e-12), np.log(m[j] + 1e-12), np.log(m[j + 1] + 1e-12)
            d = a - 2 * b + c
            off = 0.5 * (a - c) / d if d < 0 else 0.0
            f = freqs[band[0] + j] + off * (SR / n)
            cents = 1200 * np.log2(f / 440.0)
            devs.append(((cents + 50) % 100) - 50)
    if len(devs) < 50:
        return None, None
    devs = np.array(devs)
    tuning = np.degrees(np.angle(np.mean(np.exp(1j * np.radians(devs * 3.6))))) / 3.6
    off = np.abs(((devs - tuning + 50) % 100) - 50)
    score = float(np.mean(off > 30))
    label = "vocal" if score > 0.42 else ("instrumental" if score < 0.30 else "unsure")
    return label, round(score, 3)


def structure(x, o, bpm):
    """First beat, first downbeat, intro / outro (in bars and seconds). Rough, for mixing hints."""
    T = 60 * FPS / bpm                                  # frames per beat
    nb = int(round(T))
    nbeats = int((len(o) - 1) // T)
    if nbeats < 64:
        return {}
    # beat phase: where in the beat period the hits land, over the whole track
    pos = np.arange(nbeats)[:, None] * T + np.arange(nb)[None, :] * (T / nb)
    fold = np.interp(pos.ravel(), np.arange(len(o)), o).reshape(nbeats, nb).mean(axis=0)
    phase = float(np.argmax(fold)) * T / nb
    beats = phase + np.arange(nbeats) * T             # frames
    sm = np.convolve(o, np.ones(5) / 5, mode="same")
    strength = np.array([sm[int(b)] if int(b) < len(sm) else 0 for b in beats])
    strong = strength > 0.5 * np.median(strength[strength > 0]) if (strength > 0).any() else strength > 0
    if not strong.any():
        return {}
    first = int(np.flatnonzero(strong)[0])

    # loudness per beat (from the samples)
    hop = drift.HOP
    e = []
    for b in beats:
        s0 = int(b * hop)
        seg = x[s0:s0 + int(T * hop)]
        e.append(10 * np.log10(np.mean(seg * seg) + 1e-10) if len(seg) else -100)
    e = np.array(e)
    # downbeat = the beat position (0-3) where the music changes most
    nov = np.abs(np.diff(e, prepend=e[0]))
    db = int(np.argmax([nov[k::4][1:].sum() for k in range(4)]))
    first_db = first + ((db - first) % 4)

    bars_start = np.arange(first_db, nbeats - 3, 4)
    if len(bars_start) < 24:
        return {"first_beat_s": round(beats[first] / FPS, 3), "first_downbeat_s": round(beats[first_db] / FPS, 3)}
    bar_e = np.array([e[i:i + 4].mean() for i in bars_start])
    bar_o = np.array([sm[int(beats[i]):int(beats[min(i + 4, nbeats - 1)])].mean() for i in bars_start])
    feat = (bar_e - bar_e.mean()) / (bar_e.std() + 1e-9) + (bar_o - bar_o.mean()) / (bar_o.std() + 1e-9)
    nbars = len(feat)

    def best_boundary(cands, rising):
        best, val = None, 0.0
        for k in cands:
            if k < 4 or k > nbars - 4:
                continue
            d = feat[k:k + 8].mean() - feat[max(0, k - 8):k].mean()
            d = d if rising else -d
            if d > val:
                best, val = k, d
        return best, val

    intro_k, iv = best_boundary(range(8, int(nbars * 0.45) + 1, 8), True)
    outro_k, ov = best_boundary([nbars - k for k in range(8, int(nbars * 0.45) + 1, 8)], False)
    out = {"first_beat_s": round(beats[first] / FPS, 3),
           "first_downbeat_s": round(beats[first_db] / FPS, 3)}
    if intro_k and iv > 0.8:
        out["intro_bars"] = int(intro_k)
        out["intro_s"] = round((beats[bars_start[intro_k]] - beats[first_db]) / FPS, 1)
        out["intro_end_s"] = round(beats[bars_start[intro_k]] / FPS, 3)
    if outro_k and ov > 0.8:
        out["outro_bars"] = int(nbars - outro_k)
        out["outro_start_s"] = round(beats[bars_start[outro_k]] / FPS, 3)
        out["outro_s"] = round(len(x) / SR - out["outro_start_s"], 1)
    return out


def analyse(path, x=None, cfg=None, bpm=None):
    res = {"features_version": FEATURES_VERSION}
    if x is None:
        x = drift.decode_mono(path, (cfg or {}).get("max_minutes", 20))
    if len(x) < SR * 20:
        res["note"] = "too short to analyse"
        return res
    k = keymod.detect_key(x)
    if k:
        res.update(key_camelot=k["camelot"], key_name=k["name"], key_conf=k["confidence"])
    o = drift.onset_curve(x)
    if not bpm:
        bpm, _ = drift.estimate_tempo(o, 70, 180)
    try:
        res.update(structure(x, o, bpm))
    except Exception as e:  # noqa: BLE001
        res["structure_error"] = str(e)
    wf, bright = waveform_and_bands(x)
    res["waveform"] = wf
    # energy: loudness of the loud parts + how busy (hits per second) + brightness
    blk = SR // 2
    rms = np.sqrt(np.mean(x[: len(x) // blk * blk].reshape(-1, blk) ** 2, axis=1) + 1e-12)
    loud_db = 20 * np.log10(np.percentile(rms, 90) + 1e-9)
    hits = np.flatnonzero((o[1:-1] > o[:-2]) & (o[1:-1] >= o[2:]) & (o[1:-1] > 1.0))
    rate = len(hits) / (len(x) / SR)
    e = 0.45 * _norm01(loud_db, -22, -7) + 0.35 * _norm01(rate, 1.5, 9) + 0.20 * _norm01(bright, 0.01, 0.12)
    res["energy"] = int(round(1 + 9 * e))
    res["energy_detail"] = {"loud_db": round(loud_db, 1), "hits_per_s": round(rate, 2), "bright": round(bright, 3)}
    res["vocal"], res["vocal_score"] = vocal_guess(x)
    res["fingerprint"], res["fp_duration"] = fingerprint(path)
    return res
