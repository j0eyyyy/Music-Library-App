"""
key.py -- musical key, shown in Camelot notation (Mixed In Key style: 8A = A minor).

  parse_key("Am") / parse_key("8A") / parse_key("A minor") / parse_key("G#m") -> ("8A", "A minor")
  detect_key(samples_mono_22050) -> {"camelot": "8A", "name": "A minor", "confidence": 0.31}
  analyse_file(path) -> same, decoding the file itself (read-only)

Detection: a pitch-class profile (how much of each of the 12 notes is in the track),
compared against major/minor key templates tuned for electronic music. A key tag already in
the file (Mixed In Key, Beatport, rekordbox write one) is always preferred over detection.
Nothing is ever written to your files.
"""
import re
import subprocess

import numpy as np

KEY_VERSION = 2
SR = 22050

NOTES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
_ALIASES = {"C#": "Db", "D#": "Eb", "Gb": "F#", "G#": "Ab", "A#": "Bb", "Cb": "B", "Fb": "E",
            "E#": "F", "B#": "C"}
# Camelot wheel numbers
MINOR_CAMELOT = {"Ab": 1, "Eb": 2, "Bb": 3, "F": 4, "C": 5, "G": 6, "D": 7, "A": 8, "E": 9,
                 "B": 10, "F#": 11, "Db": 12}
MAJOR_CAMELOT = {"B": 1, "F#": 2, "Db": 3, "Ab": 4, "Eb": 5, "Bb": 6, "F": 7, "C": 8, "G": 9,
                 "D": 10, "A": 11, "E": 12}
CAMELOT_TO = {}
for _n, _c in MINOR_CAMELOT.items():
    CAMELOT_TO[f"{_c}A"] = f"{_n} minor"
for _n, _c in MAJOR_CAMELOT.items():
    CAMELOT_TO[f"{_c}B"] = f"{_n} major"

# Open Key notation (Traktor): 1m = A minor = Camelot 8A, 1d = C major = 8B.
def _openkey_to_camelot(num, mode):
    c = ((num + 6) % 12) + 1
    return f"{c}{'A' if mode == 'm' else 'B'}"


def parse_key(text):
    """Any common key spelling -> (camelot, name), or (None, None)."""
    s = (text or "").strip()
    if not s:
        return None, None
    m = re.fullmatch(r"0?(\d{1,2})\s*([AaBb])", s)                 # Camelot 8A
    if m and 1 <= int(m.group(1)) <= 12:
        c = f"{int(m.group(1))}{m.group(2).upper()}"
        return c, CAMELOT_TO[c]
    m = re.fullmatch(r"0?(\d{1,2})\s*([dDmM])", s)                 # Open Key 1m / 1d
    if m and 1 <= int(m.group(1)) <= 12:
        c = _openkey_to_camelot(int(m.group(1)), m.group(2).lower())
        return c, CAMELOT_TO[c]
    s2 = s.replace("♯", "#").replace("♭", "b").replace("-", " ").strip()
    m = re.fullmatch(r"([A-Ga-g])\s*([#b]?)\s*(m|min|minor|maj|major|M)?", s2, re.I) or \
        re.fullmatch(r"([A-Ga-g])\s*([#b]?)\s*(m|min|minor|maj|major)\b.*", s2, re.I)
    if not m:
        return None, None
    note = m.group(1).upper() + (m.group(2) or "")
    note = _ALIASES.get(note, note)
    q = (m.group(3) or "")
    minor = q.lower() in ("m", "min", "minor") and q != "M"
    if note not in MINOR_CAMELOT:
        return None, None
    c = f"{MINOR_CAMELOT[note]}A" if minor else f"{MAJOR_CAMELOT[note]}B"
    return c, CAMELOT_TO[c]


# Key templates (Temperley's profiles), for C major / C minor. In tests they cope best with
# the extra 5ths that instrument harmonics add.
MAJOR = np.array([0.748, 0.060, 0.488, 0.082, 0.670, 0.460, 0.096, 0.715, 0.104, 0.366, 0.057, 0.400])
MINOR = np.array([0.712, 0.084, 0.474, 0.618, 0.049, 0.460, 0.105, 0.747, 0.404, 0.067, 0.133, 0.330])


def chroma(x):
    """
    12-bin pitch-class profile of the whole track.

    Each semitone from C3 (131 Hz) to B6 (1976 Hz) - exactly four octaves, so no note gets more
    say than another - gets the weighted MEAN of the FFT bins around it (bins are linear in Hz,
    so summing them would favour the higher notes and pull every track towards the same keys).
    Per frame the spectrum is whitened (its overall tilt and median level removed), so noise, hats
    and reverb count for little and only notes that stand out add up.
    """
    n = 8192
    hop = 4096
    if len(x) < n * 4:
        return None
    win = np.hanning(n).astype(np.float32)
    freqs = np.fft.rfftfreq(n, 1.0 / SR)
    lo_note, n_notes = 48, 48                       # C3 .. B6
    sel = np.flatnonzero((freqs >= 440 * 2 ** ((lo_note - 0.5 - 69) / 12)) &
                         (freqs < 440 * 2 ** ((lo_note + n_notes - 0.5 - 69) / 12)))
    midi = 69 + 12 * np.log2(freqs[sel] / 440.0)
    note = np.round(midi).astype(int) - lo_note
    w = np.cos(np.pi * (midi - np.round(midi))) ** 2      # bins near a semitone centre count most
    wsum = np.bincount(note, weights=w, minlength=n_notes)
    M = np.zeros((n_notes, len(sel)))
    M[note, np.arange(len(sel))] = w / wsum[note]           # bins -> weighted mean per note
    k = np.vstack([np.ones(n_notes), np.arange(n_notes) - n_notes / 2]).T
    P = (k @ np.linalg.pinv(k)).T                            # projects a frame onto a straight line
    frames = np.lib.stride_tricks.sliding_window_view(x, n)[::hop]
    total = np.zeros(12)
    for i in range(0, frames.shape[0], 256):
        mag = np.abs(np.fft.rfft(frames[i:i + 256] * win, axis=1))[:, sel]
        notes = np.log1p(mag @ M.T * 1000)                  # (frames, 48), log loudness per note
        notes = notes - notes @ P                           # remove the frame's overall tilt
        notes = np.clip(notes - np.median(notes, axis=1, keepdims=True), 0, None)
        total += notes.reshape(-1, 4, 12).sum(axis=(0, 1))
    return total


def detect_key(x):
    c = chroma(x)
    if c is None or c.sum() <= 0:
        return None
    c = c / c.sum()
    scores = []
    for tonic in range(12):
        for mode, prof in (("major", MAJOR), ("minor", MINOR)):
            scores.append((float(np.corrcoef(c, np.roll(prof, tonic))[0, 1]), tonic, mode))
    scores.sort(reverse=True)
    best, second = scores[0], scores[1]
    note = NOTES[best[1]]
    cam = f"{MINOR_CAMELOT[note]}A" if best[2] == "minor" else f"{MAJOR_CAMELOT[note]}B"
    return {"camelot": cam, "name": f"{note} {best[2]}",
            "confidence": round(best[0] - second[0] + best[0] * 0.1, 3)}


def analyse_file(path, max_minutes=20):
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-i", path, "-map", "0:a:0",
                        "-t", str(int(max_minutes * 60)), "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1"],
                       capture_output=True)
    if r.returncode != 0 and not r.stdout:
        raise RuntimeError("ffmpeg couldn't decode the file")
    return detect_key(np.frombuffer(r.stdout, dtype="<f4"))
