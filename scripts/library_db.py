"""
library_db.py -- the app's database: library.db in the project folder (SQLite, no server).

Tables
  releases        one row per release folder: Discogs ID, styles, label, year, catalog,
                  the folder name it *would* get, and whether you've verified the ID
  tracks          one row per audio file: tags, check result, CDJ playability,
                  club-ready verdict, drift result
  playlists       your playlists
  playlist_tracks which tracks are in which playlist, in order

Raw Discogs API responses stay in reports/discogs_cache.sqlite (shared with dry_run.py),
so nothing is fetched twice.

Nothing in here touches audio files. Moving / renaming files is done by other scripts,
on --apply only.
"""
import json
import os
import re
import sqlite3
import time

from common import PROJECT_DIR

DB_PATH = os.path.join(PROJECT_DIR, "library.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS releases (
    id            INTEGER PRIMARY KEY,
    path          TEXT UNIQUE NOT NULL,
    name          TEXT,
    library       TEXT,
    missing       INTEGER DEFAULT 0,
    -- Discogs
    discogs_id    INTEGER,
    master_id     INTEGER,
    d_artist      TEXT,
    d_title       TEXT,
    label         TEXT,
    catalog       TEXT,
    year          TEXT,
    year_source   TEXT,
    styles        TEXT,          -- "Deep House; Tech House"
    discogs_url   TEXT,
    proposed_name TEXT,          -- "[CAT] Artist - Title [Year]" for the later rename step
    match_source  TEXT,          -- usb_csv / csv / search / manual
    match_status  TEXT,          -- matched / review / none
    verified      INTEGER DEFAULT 0,
    confidence    INTEGER,
    candidates    TEXT,          -- JSON list for the review screen
    track_check   TEXT,
    match_notes   TEXT,
    discogs_updated REAL
);

CREATE TABLE IF NOT EXISTS tracks (
    id            INTEGER PRIMARY KEY,
    path          TEXT UNIQUE NOT NULL,
    release_id    INTEGER REFERENCES releases(id),
    file          TEXT,
    size          INTEGER,
    mtime         REAL,
    audio_md5     TEXT,          -- hash of the decoded audio: survives renames and retagging
    missing       INTEGER DEFAULT 0,
    -- tags as found in the file
    artist TEXT, title TEXT, album TEXT, label TEXT, genre TEXT, grouping TEXT,
    year TEXT, tag_bpm REAL,
    -- technical
    format TEXT, codec TEXT, sample_rate INTEGER, bit_depth INTEGER, bitrate_kbps INTEGER,
    channels INTEGER, duration_s REAL,
    check_status TEXT, check_problems TEXT, check_notes TEXT,
    cdj TEXT, cdj_reason TEXT, lossless_check TEXT, cutoff_khz REAL,
    lufs REAL, true_peak REAL,
    club TEXT,                   -- ready / ready_warn / convert / not_ready
    check_raw TEXT,              -- raw measurements, so a changed threshold/CDJ needs no re-decode
    check_version TEXT,
    checked REAL,
    -- drift
    bpm REAL, drift_class TEXT, grid_off_ms REAL, grid_max_ms REAL, jitter_ms REAL,
    bpm_min REAL, bpm_max REAL, beat_clarity REAL, drift_note TEXT,
    drift_regions TEXT, drift_curve TEXT, bpm_curve TEXT,
    drift_version INTEGER,
    drifted REAL
);
CREATE INDEX IF NOT EXISTS tracks_release ON tracks(release_id);
CREATE INDEX IF NOT EXISTS tracks_md5 ON tracks(audio_md5);
CREATE INDEX IF NOT EXISTS tracks_sizemtime ON tracks(size, mtime);

CREATE TABLE IF NOT EXISTS playlists (
    id       INTEGER PRIMARY KEY,
    name     TEXT UNIQUE NOT NULL,
    created  REAL,
    updated  REAL
);
CREATE TABLE IF NOT EXISTS playlist_tracks (
    playlist_id INTEGER REFERENCES playlists(id) ON DELETE CASCADE,
    track_id    INTEGER REFERENCES tracks(id) ON DELETE CASCADE,
    pos         INTEGER,
    PRIMARY KEY (playlist_id, track_id)
);
"""


def connect(path=DB_PATH):
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    _migrate(db)
    return db


# Columns added after the first version: added to an existing library.db automatically.
ADDED_COLUMNS = [
    ("tracks", "style_override", "TEXT"),   # style you typed in the app (wins over everything)
    # key (Camelot, Mixed In Key style) and extra features (features.py)
    ("tracks", "tag_key", "TEXT"), ("tracks", "key_camelot", "TEXT"), ("tracks", "key_name", "TEXT"),
    ("tracks", "key_source", "TEXT"), ("tracks", "key_conf", "REAL"), ("tracks", "key_detected", "TEXT"),
    ("tracks", "energy", "INTEGER"), ("tracks", "energy_detail", "TEXT"),
    ("tracks", "first_beat_s", "REAL"), ("tracks", "first_downbeat_s", "REAL"),
    ("tracks", "intro_bars", "INTEGER"), ("tracks", "intro_s", "REAL"), ("tracks", "intro_end_s", "REAL"),
    ("tracks", "outro_bars", "INTEGER"), ("tracks", "outro_s", "REAL"), ("tracks", "outro_start_s", "REAL"),
    ("tracks", "vocal", "TEXT"), ("tracks", "vocal_score", "REAL"),
    ("tracks", "waveform", "TEXT"), ("tracks", "fingerprint", "TEXT"), ("tracks", "fp_duration", "REAL"),
    ("tracks", "artwork", "TEXT"), ("tracks", "features_version", "INTEGER"), ("tracks", "featured", "TEXT"),
]


def _migrate(db):
    for table, col, typ in ADDED_COLUMNS:
        have = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    db.commit()


def club_verdict(check_status, cdj):
    """The one-word answer the app filters on."""
    if check_status == "FAIL":
        return "not_ready"
    if cdj == "CONVERT":
        return "convert"
    if check_status == "WARN":
        return "ready_warn"
    if check_status == "PASS":
        return "ready"
    return None


CLUB_LABELS = {
    "ready": "Club-ready",
    "ready_warn": "Club-ready (warnings)",
    "convert": "Convert to AIFF first",
    "not_ready": "Not club-ready",
}


def upsert_release(db, path, **fields):
    row = db.execute("SELECT id FROM releases WHERE path=?", (path,)).fetchone()
    if row:
        if fields:
            sets = ", ".join(f"{k}=?" for k in fields)
            db.execute(f"UPDATE releases SET {sets} WHERE id=?", (*fields.values(), row["id"]))
        return row["id"]
    cols = ["path"] + list(fields)
    cur = db.execute(f"INSERT INTO releases ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     (path, *fields.values()))
    return cur.lastrowid


def update_track(db, track_id, fields):
    sets = ", ".join(f"{k}=?" for k in fields)
    db.execute(f"UPDATE tracks SET {sets} WHERE id=?", (*fields.values(), track_id))


def insert_track(db, fields):
    cols = list(fields)
    cur = db.execute(f"INSERT INTO tracks ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                     tuple(fields.values()))
    return cur.lastrowid


def jdump(v):
    return json.dumps(v, ensure_ascii=False, default=_plain) if v is not None else None


def _plain(o):
    """numpy numbers -> plain Python numbers for JSON."""
    if hasattr(o, "item"):
        return o.item()
    if hasattr(o, "tolist"):
        return o.tolist()
    raise TypeError(f"can't store {type(o).__name__}")


def now():
    return time.time()


# --------------------------------------------------------------------------
# Which style does a track have?
# --------------------------------------------------------------------------

BROAD_GENRES = {"electronic", "dance", "electronica", "other", "unknown", "genre", "music",
                "electronic dance music", "edm", "club", "various"}


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def effective_style(t):
    """
    (style, source) for a track row with: style_override, styles + discogs_id (release),
    genre, grouping, label / tag_label, d_label, album, artist.

      1. what you typed in the app
      2. Discogs styles, only for a release with a Discogs ID
      3. the file's own Genre / Grouping tag, unless it's really the label, the artist,
         the album, or a broad genre like "Electronic"
    """
    if (t.get("style_override") or "").strip():
        return t["style_override"].strip(), "you"
    if t.get("styles") and t.get("discogs_id"):
        return t["styles"], "discogs"
    not_styles = {_norm(t.get(k)) for k in ("label", "tag_label", "d_label", "album", "artist")} - {""}
    for key in ("genre", "grouping"):
        parts = [p.strip() for p in re.split(r"[;,/]", t.get(key) or "") if p.strip()]
        keep = [p for p in parts if _norm(p) not in not_styles and p.lower() not in BROAD_GENRES
                and not re.fullmatch(r"[\d\W]+", p)]
        if keep:
            return "; ".join(keep), "tag"
    return "", ""
