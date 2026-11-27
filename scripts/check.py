#!/usr/bin/env python3
"""
check.py -- Phase 1: technical check of releases before rename / tag / convert.

Usage (from the project folder, venv active):
    python3 scripts/check.py "<folder>"              # report only, changes nothing
    python3 scripts/check.py "<folder>" --apply      # also moves FAILED releases to Quarantine

<folder> can be either
  - a folder of release folders (e.g. your Soulseek "complete" folder), or
  - a single release folder (audio files directly inside it).

What it checks, per track (PASS / WARN / FAIL with plain-English reasons):
  - format, codec, sample rate, bit depth, bitrate
  - full decode with ffmpeg: decode errors or a cut-short file = FAIL
  - lossless files: spectral cutoff check for fake lossless / fake hi-res
    (WARN with a confidence level, never FAIL); 24-bit files that only
    contain 16-bit audio (WARN)
  - lossy files: bitrate reported, WARN if under the configured minimum (320)
  - true peak (dBTP) and integrated loudness (LUFS): info only
  - long silence at start/end, DC offset, mono, one dead channel,
    out-of-phase stereo: WARN
  - whether it plays on the target CDJ profile from config.json
    (shown in its own column: PLAYS / CONVERT. Not counted as a WARN,
    because converting is a normal step handled in Phase 3.)

A release is FAIL if any track fails (or it has no audio), WARN if any
track warns, otherwise PASS.

Output (in reports/):
  check_<folder>_tracks.csv    one row per track
  check_<folder>_releases.csv  one row per release
  check_cache.sqlite           analysis cache - unchanged files aren't re-decoded
  change_log.csv               every Quarantine move (only with --apply)

With --apply, FAILED releases are moved to the Quarantine folder
(config.json -> paths.quarantine; if empty: "_Quarantine" inside the
library folder), with a short "<release> - CHECK REPORT.txt" next to each.
Never overwrites: if the destination already exists the move is skipped
and flagged.

Needs: ffmpeg + ffprobe on PATH, and numpy (pip install numpy).
"""

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

try:
    import numpy as np
except ImportError:
    sys.exit("numpy is missing. With your venv active run:  pip install numpy")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")
REPORTS_DIR = os.path.join(PROJECT_DIR, "reports")
CACHE_PATH = os.path.join(REPORTS_DIR, "check_cache.sqlite")
CHANGE_LOG = os.path.join(REPORTS_DIR, "change_log.csv")

# Bump when the analysis itself changes, so cached results are redone.
ANALYSIS_VERSION = 2   # v2: adds pcm_md5 (hash of the decoded audio, used to recognise renamed files)

AUDIO_EXTS = {
    ".flac", ".mp3", ".m4a", ".mp4", ".aac", ".wav", ".wave", ".aif", ".aiff",
    ".aifc", ".alac", ".ogg", ".oga", ".opus", ".wv", ".ape", ".wma", ".dsf",
    ".dff", ".mp2", ".ac3", ".tta",
}
LOSSY_CODECS = {"mp3", "mp2", "aac", "vorbis", "opus", "wmav1", "wmav2",
                "wmapro", "ac3", "eac3", "mp3float"}

DEFAULT_CHECK = {
    "min_lossy_kbps": 320,           # lossy files under this -> WARN
    "silence_threshold_dbfs": -60,   # anything quieter counts as silence
    "long_silence_seconds": 3.0,     # silence longer than this at start/end -> WARN
    "dc_offset_warn": 0.003,         # |mean| of a channel (0.3% of full scale) -> WARN
    "phase_correlation_warn": -0.1,  # L/R correlation below this -> WARN out of phase
    "workers": 4,                    # files analysed in parallel
}
DEFAULT_TARGET = "XDJ-1000 mk1"
# What each player can read from USB (best-known specs; config.json "cdj_profiles" can add or override).
_STD = [44100, 48000]
_HI = [44100, 48000, 88200, 96000]
_BASIC = ["MP3", "AAC", "WAV", "AIFF"]
_LOSSLESS = _BASIC + ["FLAC", "ALAC"]
DEFAULT_PROFILES = {
    "CDJ-3000":       {"formats": _LOSSLESS, "sample_rates": _HI,  "bit_depths": [16, 24]},
    "CDJ-2000NXS2":   {"formats": _LOSSLESS, "sample_rates": _HI,  "bit_depths": [16, 24]},
    "CDJ-2000NXS":    {"formats": _BASIC,    "sample_rates": _STD, "bit_depths": [16, 24]},
    "CDJ-900NXS":     {"formats": _BASIC,    "sample_rates": _STD, "bit_depths": [16, 24]},
    "CDJ-2000":       {"formats": _BASIC,    "sample_rates": _STD, "bit_depths": [16, 24]},
    "XDJ-1000 mk1":   {"formats": _BASIC,    "sample_rates": _STD, "bit_depths": [16, 24]},
    "XDJ-1000MK2":    {"formats": _LOSSLESS, "sample_rates": _STD, "bit_depths": [16, 24]},
    "XDJ-XZ":         {"formats": _LOSSLESS, "sample_rates": _STD, "bit_depths": [16, 24]},
    "XDJ-RX3":        {"formats": _LOSSLESS, "sample_rates": _STD, "bit_depths": [16, 24]},
    "XDJ-RX2":        {"formats": _BASIC,    "sample_rates": _STD, "bit_depths": [16, 24]},
    "OPUS-QUAD":      {"formats": _LOSSLESS, "sample_rates": _STD, "bit_depths": [16, 24]},
}
# The player picked in the app (Library app > Target player). Wins over config.json's target_cdj.
PLAYER_PATH = os.path.join(PROJECT_DIR, "player.json")

# ffmpeg messages that come from reading tags/metadata, not from decoding audio.
TAG_ERROR_RE = re.compile(
    r"BOM value|comment frame|ID3|id3v2|APE ?tag|Vorbis ?comment|metadata|"
    r"attached pic|cover art|Error reading .* frame, skipped|EXIF|IFD tree|"
    r"too short LIST tag", re.I)

SPECTRUM_N = 8192        # FFT window
BLOCK_FRAMES = 65536     # frames read from ffmpeg per block (one FFT window taken per block)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_config():
    cfg = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    check = dict(DEFAULT_CHECK)
    check.update(cfg.get("check") or {})
    profiles = dict(DEFAULT_PROFILES)
    profiles.update(cfg.get("cdj_profiles") or {})
    target = cfg.get("target_cdj") or DEFAULT_TARGET
    try:
        with open(PLAYER_PATH, encoding="utf-8") as f:
            picked = (json.load(f) or {}).get("target")
        if picked in profiles:
            target = picked
    except (OSError, ValueError, AttributeError):
        pass
    if target not in profiles:
        sys.exit(f'config.json: target_cdj "{target}" is not in cdj_profiles')
    quarantine = ((cfg.get("paths") or {}).get("quarantine") or "").strip()
    return {"check": check, "target": target, "profile": profiles[target], "profiles": profiles,
            "quarantine": quarantine}


# --------------------------------------------------------------------------
# Finding releases and files
# --------------------------------------------------------------------------

def nfc(s):
    return unicodedata.normalize("NFC", s)


def is_audio(name):
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in AUDIO_EXTS


def find_releases(root, quarantine_dir):
    """Returns (list of release folders, library root)."""
    root = os.path.abspath(root)
    names = os.listdir(root)
    if any(is_audio(n) and os.path.isfile(os.path.join(root, n)) for n in names):
        return [root], os.path.dirname(root)
    q = os.path.abspath(quarantine_dir) if quarantine_dir else None
    rels = []
    for d in sorted(names, key=lambda s: nfc(s).lower()):
        p = os.path.join(root, d)
        if d.startswith(".") or not os.path.isdir(p):
            continue
        if d == "_Quarantine" or (q and os.path.abspath(p) == q):
            continue
        rels.append(p)
    return rels, root


def audio_files(release):
    out = []
    for dp, dns, fns in os.walk(release):
        dns[:] = sorted(d for d in dns if not d.startswith("."))
        for f in sorted(fns, key=lambda s: nfc(s).lower()):
            if is_audio(f):
                out.append(os.path.join(dp, f))
    return out


# --------------------------------------------------------------------------
# Analysis (cached) -- raw measurements only, no thresholds applied here
# --------------------------------------------------------------------------

def probe(path):
    cmd = ["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
           "stream=codec_name,sample_rate,channels,bits_per_raw_sample,bits_per_sample,"
           "sample_fmt,bit_rate,duration,duration_ts,time_base"
           ":format=format_name,duration,bit_rate",
           "-of", "json", path]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        return None, (r.stderr.decode("utf-8", "replace").strip() or "ffprobe failed")
    try:
        d = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError:
        return None, "ffprobe output unreadable"
    streams = d.get("streams") or []
    if not streams:
        return None, "no audio stream found"
    return {"stream": streams[0], "format": d.get("format") or {}}, None


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def describe_format(codec, format_name, ext):
    c = codec or ""
    fmt = format_name or ""
    if c in ("mp3", "mp3float"):
        return "MP3"
    if c == "aac":
        return "AAC"
    if c == "alac":
        return "ALAC"
    if c == "flac":
        return "FLAC"
    if c.startswith("pcm_"):
        if "aiff" in fmt:
            base = "AIFF"
        elif "wav" in fmt:
            base = "WAV"
        else:
            base = ext.lstrip(".").upper()
        if c.startswith("pcm_f"):
            return base + " (float)"
        return base
    return (c or ext.lstrip(".")).upper()


def expected_frames(stream, fmt, sr):
    dts, tb = _i(stream.get("duration_ts")), stream.get("time_base")
    if dts and tb and "/" in tb:
        num, den = tb.split("/")
        try:
            return dts * int(num) / int(den) * sr
        except (ValueError, ZeroDivisionError):
            pass
    d = _f(stream.get("duration")) or _f(fmt.get("duration"))
    return d * sr if d else None


def spectral_cutoff(P, nwin, sr):
    """Highest frequency with real content, and how sharp the drop above it is."""
    if P is None or nwin < 5:
        return None
    freqs = np.fft.rfftfreq(SPECTRUM_N, 1.0 / sr)
    db = 10 * np.log10(P / nwin + 1e-30)
    binhz = sr / SPECTRUM_N
    k = max(3, int(round(200 / binhz)))
    sm = np.convolve(db, np.ones(k) / k, mode="same")
    nyq = sr / 2
    ref = float(np.median(sm[(freqs >= 1000) & (freqs <= 8000)]))
    valid_idx = np.flatnonzero(freqs <= nyq - 300)  # keep clear of the smoothing edge
    last_valid = int(valid_idx[-1])
    above = np.flatnonzero(sm[: last_valid + 1] > ref - 60)
    if above.size == 0:
        return None
    c = int(above[-1])
    lo = max(0, c - int(1500 / binhz))
    hi = min(last_valid, c + int(500 / binhz))
    return {"cutoff_hz": float(freqs[c]), "drop_db": float(sm[lo] - sm[hi])}


def decode_analyse(path, sr, ch, want_spectrum, check_lsb, silence_thr):
    errf = tempfile.TemporaryFile()
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", path,
         "-map", "0:a:0", "-f", "s32le", "-acodec", "pcm_s32le", "pipe:1"],
        stdout=subprocess.PIPE, stderr=errf)
    bpf = 4 * ch
    total = 0
    peak = 0.0
    sums = np.zeros(ch, dtype=np.float64)
    sLL = sRR = sLR = 0.0
    first = last = None
    lowbits = 0
    P = None
    nwin = 0
    hann = np.hanning(SPECTRUM_N).astype(np.float32)
    md5 = hashlib.md5()
    leftover = b""
    while True:
        buf = proc.stdout.read(BLOCK_FRAMES * bpf)
        if not buf:
            break
        buf = leftover + buf
        usable = len(buf) // bpf * bpf
        leftover, buf = buf[usable:], buf[:usable]
        if not buf:
            continue
        md5.update(buf)
        xi = np.frombuffer(buf, dtype="<i4").reshape(-1, ch)
        n = xi.shape[0]
        if check_lsb and (lowbits & 0xFF00) != 0xFF00:
            lowbits |= int(np.bitwise_or.reduce((xi & 0xFF00).ravel()))
        x = xi.astype(np.float32) * (1.0 / 2147483648.0)
        a = np.abs(x).max(axis=1)
        peak = max(peak, float(a.max()))
        sums += x.sum(axis=0, dtype=np.float64)
        if ch >= 2:
            L = x[:, 0].astype(np.float64)
            R = x[:, 1].astype(np.float64)
            sLL += float(L @ L)
            sRR += float(R @ R)
            sLR += float(L @ R)
        idx = np.flatnonzero(a > silence_thr)
        if idx.size:
            if first is None:
                first = total + int(idx[0])
            last = total + int(idx[-1])
        if want_spectrum and n >= SPECTRUM_N:
            m = x.mean(axis=1) if ch > 1 else x[:, 0]
            s0 = (n - SPECTRUM_N) // 2
            seg = m[s0:s0 + SPECTRUM_N]
            if float(np.sqrt(np.mean(seg * seg))) > 1e-4:
                spec = np.abs(np.fft.rfft(seg * hann)) ** 2
                P = spec if P is None else P + spec
                nwin += 1
        total += n
    proc.stdout.close()
    rc = proc.wait()
    errf.seek(0)
    err = errf.read().decode("utf-8", "replace").strip()
    errf.close()
    return {
        "rc": rc, "errors": err, "frames": total, "peak": peak,
        "dc": [float(s / total) if total else 0.0 for s in sums],
        "sLL": sLL, "sRR": sRR, "sLR": sLR,
        "first_loud": first, "last_loud": last,
        "lowbits": lowbits,
        "pcm_md5": md5.hexdigest() if total else None,
        "spectrum": spectral_cutoff(P, nwin, sr) if want_spectrum else None,
    }


def loudness(path):
    """Integrated LUFS and true peak (dBTP) via ffmpeg's ebur128 filter."""
    for af in ("ebur128=peak=true:framelog=verbose", "ebur128=peak=true"):
        r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-i", path,
                            "-map", "0:a:0", "-af", af, "-f", "null", "-"],
                           capture_output=True)
        err = r.stderr.decode("utf-8", "replace")
        if r.returncode == 0:
            break
    else:
        return None, None
    summary = err[err.rfind("Summary:"):] if "Summary:" in err else err
    i = re.findall(r"I:\s+(-?[\d.]+|-inf) LUFS", summary)
    p = re.findall(r"Peak:\s+(-?[\d.]+|-inf) dBFS", summary)
    lufs = _f(i[-1]) if i and i[-1] != "-inf" else None
    tp = _f(p[-1]) if p and p[-1] != "-inf" else None
    return lufs, tp


def analyse_file(path, silence_dbfs):
    raw = {"version": ANALYSIS_VERSION}
    pr, err = probe(path)
    if pr is None:
        raw["probe_error"] = err
        return raw
    st, fm = pr["stream"], pr["format"]
    codec = st.get("codec_name") or ""
    sr = _i(st.get("sample_rate")) or 0
    ch = _i(st.get("channels")) or 0
    ext = os.path.splitext(path)[1].lower()
    lossy = codec in LOSSY_CODECS
    bd = None
    if not lossy:
        bd = _i(st.get("bits_per_raw_sample")) or _i(st.get("bits_per_sample")) or None
        if not bd:
            bd = {"s16": 16, "s16p": 16, "flt": 32, "fltp": 32, "dbl": 64}.get(st.get("sample_fmt"))
    br = _f(st.get("bit_rate")) or _f(fm.get("bit_rate"))
    raw.update({
        "codec": codec, "format": describe_format(codec, fm.get("format_name"), ext),
        "lossy": lossy, "sample_rate": sr, "channels": ch, "bit_depth": bd,
        "bitrate_kbps": round(br / 1000) if br else None,
        "expected_frames": expected_frames(st, fm, sr) if sr else None,
    })
    if not sr or not ch:
        raw["probe_error"] = "no sample rate / channel info"
        return raw
    raw["decode"] = decode_analyse(
        path, sr, ch,
        want_spectrum=not lossy,
        check_lsb=(not lossy and bd == 24),
        silence_thr=10 ** (silence_dbfs / 20.0))
    raw["lufs"], raw["true_peak"] = loudness(path)
    return raw


class Cache:
    def __init__(self, path, enabled=True):
        self.enabled = enabled
        if not enabled:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("CREATE TABLE IF NOT EXISTS results (path TEXT PRIMARY KEY, size INTEGER,"
                        " mtime REAL, key TEXT, json TEXT)")

    def get(self, path, key):
        if not self.enabled:
            return None
        st = os.stat(path)
        row = self.db.execute("SELECT size, mtime, key, json FROM results WHERE path=?",
                              (path,)).fetchone()
        if row and row[0] == st.st_size and abs(row[1] - st.st_mtime) < 1e-3 and row[2] == key:
            return json.loads(row[3])
        return None

    def put(self, path, key, raw):
        if not self.enabled:
            return
        st = os.stat(path)
        self.db.execute("INSERT OR REPLACE INTO results VALUES (?,?,?,?,?)",
                        (path, st.st_size, st.st_mtime, key, json.dumps(raw)))
        self.db.commit()


# --------------------------------------------------------------------------
# Evaluation -- thresholds from config turned into PASS / WARN / FAIL
# --------------------------------------------------------------------------

def mmss(sec):
    sec = int(round(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def lossless_verdict(spec, sr):
    """-> (confidence or None, text). Confidence is high/medium/low when suspicious."""
    if spec is None:
        return None, "not enough audio to analyse"
    c = spec["cutoff_hz"]
    ck = c / 1000
    sharp = spec["drop_db"] >= 25
    if sr <= 48000:
        if c >= 20950:
            return None, f"full frequency range (to {ck:.1f} kHz)"
    elif c >= 26000:
        return None, f"real hi-res content (to {ck:.1f} kHz)"
    elif c > 20800 or not sharp:
        # Hi-res file with nothing above ~26 kHz: resampler filters leave a
        # soft-ish edge, so don't require a sharp cliff here.
        return "medium", (f"nothing above {ck:.1f} kHz - probably upsampled from a 44.1/48 kHz "
                          f"source, not real {sr / 1000:g} kHz")
    if not sharp:
        return None, f"high end rolls off gradually from ~{ck:.1f} kHz (normal for vinyl/older masters)"
    if c <= 17000:
        return "high", f"sharp cutoff at {ck:.1f} kHz - typical of a ~128-160 kbps MP3/AAC"
    if c <= 19700:
        return "medium", f"sharp cutoff at {ck:.1f} kHz - typical of a ~192-256 kbps MP3/AAC"
    return "low", f"sharp cutoff at {ck:.1f} kHz - could be a 320 kbps MP3, or just a low-pass in the mastering"


def cdj_check(raw, profile):
    reasons = []
    fmt = raw.get("format")
    if fmt not in profile["formats"]:
        reasons.append(f"{fmt} not supported")
    sr = raw.get("sample_rate")
    if sr and sr not in profile["sample_rates"]:
        reasons.append(f"{sr / 1000:g} kHz not supported")
    bd = raw.get("bit_depth")
    if not raw.get("lossy") and bd and bd not in profile["bit_depths"]:
        reasons.append(f"{bd}-bit not supported")
    return ("CONVERT" if reasons else "PLAYS"), "; ".join(reasons)


def evaluate(raw, cfg):
    c = cfg["check"]
    fails, warns, notes = [], [], []
    out = {"lossless_check": "", "cutoff_khz": "", "lead_silence_s": "", "tail_silence_s": "",
           "dc_offset": "", "stereo_correlation": "", "lufs": "", "true_peak_dbtp": "",
           "duration": ""}

    if raw.get("probe_error"):
        fails.append(f"can't read file: {raw['probe_error'].splitlines()[0]}")
        out.update(status="FAIL", problems="; ".join(fails), notes="", cdj="", cdj_reason="")
        return out

    sr = raw["sample_rate"]
    ch = raw["channels"]
    d = raw["decode"]
    out["cdj"], out["cdj_reason"] = cdj_check(raw, cfg["profile"])

    # Full decode / truncation. Errors from reading the tags (ID3 frames etc.)
    # are a WARN - the audio itself is fine; anything else is a FAIL.
    lines = [re.sub(r"^\[[^\]]*@ 0x[0-9a-f]+\]\s*", "", l.strip())
             for l in d["errors"].splitlines() if l.strip()]
    tag_lines = [l for l in lines if TAG_ERROR_RE.search(l)]
    audio_lines = [l for l in lines if not TAG_ERROR_RE.search(l)]
    if audio_lines or d["rc"] != 0:
        msg = audio_lines[0] if audio_lines else f"ffmpeg exit code {d['rc']}"
        more = f" (+{len(audio_lines) - 1} more)" if len(audio_lines) > 1 else ""
        fails.append(f"decode errors: {msg}{more}")
    if tag_lines:
        warns.append(f"damaged tag data (audio is fine, retagging will fix it): {tag_lines[0]}")
    if d["frames"] == 0:
        fails.append("no audio could be decoded")
    exp = raw.get("expected_frames")
    if exp and d["frames"]:
        short = (exp - d["frames"]) / sr
        tol = 0.5 if not raw["lossy"] else max(2.0, exp / sr * 0.01)
        if short > tol:
            fails.append(f"file is cut short - only {mmss(d['frames'] / sr)} of "
                         f"{mmss(exp / sr)} decodes, {short:.1f} s missing at the end (incomplete download?)")
    out["duration"] = mmss(d["frames"] / sr) if d["frames"] else ""

    # Lossy bitrate
    kbps = raw.get("bitrate_kbps")
    if raw["lossy"]:
        if kbps and kbps < c["min_lossy_kbps"] * 0.98:
            warns.append(f"lossy {raw['format']} at {kbps} kbps (under {c['min_lossy_kbps']})")
        elif not kbps:
            notes.append("bitrate unknown")

    # Lossless: spectral cutoff + padded 24-bit
    if not raw["lossy"] and d["frames"]:
        conf, text = lossless_verdict(d.get("spectrum"), sr)
        out["lossless_check"] = (f"SUSPECT ({conf}): " if conf else "OK: ") + text
        if d.get("spectrum"):
            out["cutoff_khz"] = round(d["spectrum"]["cutoff_hz"] / 1000, 1)
        if conf:
            label = "possibly upsampled (fake hi-res)" if "upsampled" in text else "possibly fake lossless"
            warns.append(f"{label}, confidence {conf}: {text}")
        if raw.get("bit_depth") == 24 and d["peak"] > 0 and (d["lowbits"] & 0xFF00) == 0:
            warns.append("24-bit file only contains 16-bit audio (padded)")

    # Silence
    if d["frames"]:
        if d["first_loud"] is None:
            warns.append("track is silent")
        else:
            lead = d["first_loud"] / sr
            tail = (d["frames"] - 1 - d["last_loud"]) / sr
            out["lead_silence_s"] = round(lead, 1)
            out["tail_silence_s"] = round(tail, 1)
            if lead > c["long_silence_seconds"]:
                warns.append(f"{lead:.1f}s of silence at the start")
            if tail > c["long_silence_seconds"]:
                warns.append(f"{tail:.1f}s of silence at the end")

    # DC offset
    if d["frames"]:
        names = ["left", "right"] if ch == 2 else [f"channel {i + 1}" for i in range(ch)]
        dcs = d["dc"]
        out["dc_offset"] = " / ".join(f"{v * 100:+.2f}%" for v in dcs[:2])
        for name, v in zip(names, dcs):
            if abs(v) > c["dc_offset_warn"]:
                warns.append(f"DC offset on {name} ({v * 100:+.2f}% of full scale)")

    # Mono / phase
    if d["frames"]:
        if ch == 1:
            warns.append("mono file (one channel)")
        elif ch >= 2:
            sLL, sRR, sLR = d["sLL"], d["sRR"], d["sLR"]
            if sLL > 0 and sRR > 0:
                corr = sLR / (sLL * sRR) ** 0.5
                out["stereo_correlation"] = round(corr, 2)
                side = max(0.0, (sLL + sRR - 2 * sLR) / 4)
                mid = (sLL + sRR + 2 * sLR) / 4
                if min(sLL, sRR) < max(sLL, sRR) * 1e-6:
                    warns.append("one channel is silent")
                elif side < mid * 1e-5:
                    warns.append("effectively mono (left and right are identical)")
                elif corr < c["phase_correlation_warn"]:
                    warns.append(f"left and right are out of phase (correlation {corr:.2f}) "
                                 f"- will cancel out on a mono system")
            elif d["first_loud"] is not None:
                warns.append("one channel is silent")

    # Loudness (info only)
    if raw.get("lufs") is not None:
        out["lufs"] = round(raw["lufs"], 1)
    if raw.get("true_peak") is not None:
        out["true_peak_dbtp"] = round(raw["true_peak"], 1)
        if raw["true_peak"] > 0:
            notes.append(f"true peak {raw['true_peak']:+.1f} dBTP (info)")

    out["status"] = "FAIL" if fails else ("WARN" if warns else "PASS")
    out["problems"] = "; ".join(fails + warns)
    out["notes"] = "; ".join(notes)
    return out


# --------------------------------------------------------------------------
# Quarantine (only with --apply)
# --------------------------------------------------------------------------

def log_change(action, source, dest, result, detail=""):
    os.makedirs(REPORTS_DIR, exist_ok=True)
    new = not os.path.exists(CHANGE_LOG)
    with open(CHANGE_LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["timestamp", "script", "action", "source", "destination", "result", "detail"])
        w.writerow([datetime.now().isoformat(timespec="seconds"), "check.py", action,
                    source, dest, result, detail])


def quarantine_release(rel, rel_row, track_rows, qdir):
    name = nfc(os.path.basename(rel))
    dest = os.path.join(qdir, name)
    report = os.path.join(qdir, f"{name} - CHECK REPORT.txt")
    if os.path.exists(dest) or os.path.exists(report):
        log_change("quarantine", rel, dest, "SKIPPED", "destination already exists")
        return f"NOT moved - '{name}' already exists in Quarantine"
    os.makedirs(qdir, exist_ok=True)
    try:
        shutil.move(rel, dest)
    except Exception as e:  # noqa: BLE001
        log_change("quarantine", rel, dest, "ERROR", str(e))
        return f"NOT moved - error: {e}"
    lines = [f"Check report for: {name}",
             f"Date: {datetime.now():%Y-%m-%d %H:%M}",
             f"Moved from: {rel}",
             f"Release status: {rel_row['status']}", ""]
    for t in track_rows:
        lines.append(f"[{t['status']}] {t['file']}")
        if t["problems"]:
            for p in t["problems"].split("; "):
                lines.append(f"    - {p}")
    with open(report, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    log_change("quarantine", rel, dest, "MOVED", rel_row["reasons"])
    return f"moved to {dest}"


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

TRACK_FIELDS = ["release", "file", "status", "problems", "notes", "format", "codec",
                "sample_rate", "bit_depth", "bitrate_kbps", "channels", "duration",
                "cdj", "cdj_reason", "lossless_check", "cutoff_khz", "lufs", "true_peak_dbtp",
                "lead_silence_s", "tail_silence_s", "dc_offset", "stereo_correlation", "path"]
RELEASE_FIELDS = ["release", "status", "tracks", "pass", "warn", "fail", "needs_conversion",
                  "formats", "reasons", "quarantine", "path"]


def slug(s):
    s = re.sub(r"[^\w\- ]+", "", nfc(s)).strip().replace(" ", "_")
    return s[:60] or "library"


def main():
    ap = argparse.ArgumentParser(description="Phase 1 technical check (read-only unless --apply).")
    ap.add_argument("folder", help="library folder (of release folders) or a single release folder")
    ap.add_argument("--apply", action="store_true", help="move FAILED releases to Quarantine")
    ap.add_argument("--workers", type=int, help="files analysed in parallel (default from config)")
    ap.add_argument("--no-cache", action="store_true", help="re-analyse everything")
    args = ap.parse_args()

    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found. Install it with:  brew install ffmpeg")

    cfg = load_config()
    folder = os.path.abspath(os.path.expanduser(args.folder))
    if not os.path.isdir(folder):
        sys.exit(f"Not a folder: {folder}")

    releases, lib_root = find_releases(folder, cfg["quarantine"])
    qdir = cfg["quarantine"] or os.path.join(lib_root, "_Quarantine")
    files = {rel: audio_files(rel) for rel in releases}
    all_files = [(rel, p) for rel in releases for p in files[rel]]
    print(f"Checking {len(releases)} release(s), {len(all_files)} audio file(s) in {folder}")
    print(f"Target player: {cfg['target']}   Mode: {'APPLY' if args.apply else 'report only'}\n")

    silence_dbfs = cfg["check"]["silence_threshold_dbfs"]
    cache_key = f"v{ANALYSIS_VERSION}|sil{silence_dbfs}"
    cache = Cache(CACHE_PATH, enabled=not args.no_cache)
    raws = {}
    todo = []
    for rel, p in all_files:
        hit = cache.get(p, cache_key)
        if hit is not None:
            raws[p] = hit
        else:
            todo.append(p)
    if len(raws):
        print(f"{len(raws)} file(s) unchanged since last check - using cached results")

    workers = args.workers or int(cfg["check"]["workers"])
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(analyse_file, p, silence_dbfs): p for p in todo}
        for fut in as_completed(futs):
            p = futs[fut]
            try:
                raw = fut.result()
            except Exception as e:  # noqa: BLE001
                raw = {"version": ANALYSIS_VERSION, "probe_error": f"analysis crashed: {e}"}
            raws[p] = raw
            if not raw.get("probe_error") or "crashed" not in raw.get("probe_error", ""):
                cache.put(p, cache_key, raw)
            done += 1
            print(f"  [{done}/{len(todo)}] {nfc(os.path.basename(os.path.dirname(p)))[:45]} / "
                  f"{nfc(os.path.basename(p))[:50]}", flush=True)
    if todo:
        print(f"\nAnalysed {len(todo)} file(s) in {time.time() - t0:.0f}s\n")

    track_rows, release_rows = [], []
    for rel in releases:
        rname = nfc(os.path.basename(rel))
        rtracks = []
        for p in files[rel]:
            ev = evaluate(raws[p], cfg)
            raw = raws[p]
            row = {k: "" for k in TRACK_FIELDS}
            row.update(ev)
            row.update({
                "release": rname, "file": nfc(os.path.relpath(p, rel)), "path": p,
                "format": raw.get("format", ""), "codec": raw.get("codec", ""),
                "sample_rate": raw.get("sample_rate") or "", "bit_depth": raw.get("bit_depth") or "",
                "bitrate_kbps": raw.get("bitrate_kbps") or "", "channels": raw.get("channels") or "",
            })
            rtracks.append(row)
        st = Counter(t["status"] for t in rtracks)
        if not rtracks:
            status, reasons = "FAIL", "no audio files found"
        else:
            status = "FAIL" if st["FAIL"] else ("WARN" if st["WARN"] else "PASS")
            # Group identical problems so the release line stays readable
            pc = Counter()
            order = []
            for t in rtracks:
                for prob in filter(None, t["problems"].split("; ")):
                    key = re.sub(r"[-+]?\d+(\.\d+)?", "#", prob)
                    if key not in pc:
                        order.append((key, prob))
                    pc[key] += 1
            parts = []
            for key, example in order:
                n = pc[key]
                parts.append(example if n == 1 else f"{n}/{len(rtracks)} tracks: {example}")
            reasons = "; ".join(parts)
        fmts = Counter(f"{t['format']} {int(t['sample_rate']) / 1000:g}k"
                       + (f"/{t['bit_depth']}" if t["bit_depth"] else "")
                       for t in rtracks if t["sample_rate"])
        release_rows.append({
            "release": rname, "status": status, "tracks": len(rtracks),
            "pass": st["PASS"], "warn": st["WARN"], "fail": st["FAIL"],
            "needs_conversion": sum(1 for t in rtracks if t["cdj"] == "CONVERT"),
            "formats": ", ".join(sorted(fmts)), "reasons": reasons, "quarantine": "", "path": rel,
            "_tracks": rtracks,
        })
        track_rows.extend(rtracks)

    # Quarantine
    failed = [r for r in release_rows if r["status"] == "FAIL"]
    if args.apply and failed:
        for r in failed:
            r["quarantine"] = quarantine_release(r["path"], r, r["_tracks"], qdir)

    # Reports
    os.makedirs(REPORTS_DIR, exist_ok=True)
    base = os.path.join(REPORTS_DIR, f"check_{slug(os.path.basename(folder))}")
    with open(base + "_tracks.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=TRACK_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(track_rows)
    with open(base + "_releases.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=RELEASE_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(release_rows)

    # Console summary
    for r in release_rows:
        conv = f"  [{r['needs_conversion']}/{r['tracks']} need AIFF for CDJ]" if r["needs_conversion"] else ""
        print(f"{r['status']:4}  {r['release']}{conv}")
        if r["reasons"]:
            for part in r["reasons"].split("; "):
                print(f"        - {part}")
        if r["quarantine"]:
            print(f"        -> {r['quarantine']}")
    c = Counter(r["status"] for r in release_rows)
    print(f"\nReleases: {c['PASS']} PASS, {c['WARN']} WARN, {c['FAIL']} FAIL")
    print(f"Reports:  {base}_releases.csv\n          {base}_tracks.csv")
    if failed and not args.apply:
        print(f"\n{len(failed)} release(s) failed. Run again with --apply to move them to:\n  {qdir}")


if __name__ == "__main__":
    main()
