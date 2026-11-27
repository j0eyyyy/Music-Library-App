"""
common.py -- things every script shares.

  load_config()   one place that reads config.json and fills in defaults
  log_change()    append one row to reports/change_log.csv (never overwritten)
  nfc()           Unicode NFC normalisation
  safe_name()     strip characters macOS / exFAT can't store in a name
  folder_name()   "[CATALOG] Artist - Title [Year]" from config's template
  track_filename()"Position Artist - Title.ext" from config's template
"""
import csv
import json
import os
import re
import unicodedata
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)
CONFIG_PATH = os.path.join(PROJECT_DIR, "config.json")
REPORTS_DIR = os.path.join(PROJECT_DIR, "reports")
CHANGE_LOG = os.path.join(REPORTS_DIR, "change_log.csv")
CHANGE_LOG_HEADER = ["timestamp", "script", "action", "source", "destination", "result", "detail"]

# The hand-reviewed USB results. Scripts may read it, nothing regenerates it.
PROTECTED_CSVS = {"dry_run_results_usb.csv"}

DEFAULTS = {
    "naming": {
        "folder_template": "[{catalog}] {artist} - {title} [{year}]",
        "track_template": "{position} {artist} - {title}",
        "no_catalog": "NOCAT",
        "various_artists": "Various",
    },
    "matching": {
        "auto_threshold": 75,        # confidence needed to mark a row "auto"
        "min_margin": 5,             # runner-up this close with a different name -> review
        "candidates_shown": 5,       # how many alternatives to keep for review
        "track_duration_tolerance": 10,  # seconds a file may differ from Discogs
    },
    "discogs": {
        "cache_days": 90,            # re-fetch cached Discogs lookups after this
    },
}

_config = None


def load_config():
    """config.json merged over DEFAULTS (one level deep). Cached."""
    global _config
    if _config is None:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        for section, values in DEFAULTS.items():
            merged = dict(values)
            merged.update(cfg.get(section) or {})
            cfg[section] = merged
        _config = cfg
    return _config


def log_change(script, action, source, destination, result, detail=""):
    """Append one row to reports/change_log.csv (same format check.py uses)."""
    os.makedirs(REPORTS_DIR, exist_ok=True)
    new = not os.path.exists(CHANGE_LOG)
    with open(CHANGE_LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(CHANGE_LOG_HEADER)
        w.writerow([datetime.now().isoformat(timespec="seconds"), script, action,
                    str(source), str(destination), result, detail])


def refuse_protected(csv_path):
    if os.path.basename(str(csv_path)) in PROTECTED_CSVS:
        raise SystemExit(f"Refusing to write {csv_path}: it's the hand-reviewed USB file. "
                         "Use a different --csv.")


def nfc(s):
    return unicodedata.normalize("NFC", s or "")


# Illegal on macOS (/ :) or exFAT (\ * ? " < > |), plus control characters.
_SEPARATOR_CHARS = re.compile(r"\s*[/\\:]\s*")
_DROP_CHARS = re.compile(r'[*?"<>|\x00-\x1f\x7f]')


def safe_name(name):
    """NFC, swap path separators / colons for ' - ', drop the other illegal characters."""
    name = nfc(name)
    name = _SEPARATOR_CHARS.sub(" - ", name)
    name = _DROP_CHARS.sub("", name)
    name = re.sub(r"\s{2,}", " ", name)
    return name.strip(" .")  # exFAT dislikes trailing dots/spaces; leading dot = hidden


def is_various(artist):
    return (artist or "").strip().lower() in {"various", "various artists", "va", "v.a.", "v/a"}


def folder_name(catalog, artist, title, year):
    n = load_config()["naming"]
    artist = n["various_artists"] if is_various(artist) else artist
    return safe_name(n["folder_template"].format(
        catalog=catalog or n["no_catalog"], artist=artist or "Unknown Artist",
        title=title or "Untitled", year=year or "0000"))


def track_filename(position, artist, title, ext):
    n = load_config()["naming"]
    stem = n["track_template"].format(position=position, artist=artist or "Unknown Artist",
                                      title=title or "Untitled")
    return safe_name(stem) + ext.lower()


def release_id_from_row(row):
    """release_id column, or the number in an old-style discogs_release_url."""
    rid = (row.get("release_id") or "").strip()
    if rid:
        return int(rid)
    m = re.search(r"/release/(\d+)", row.get("discogs_release_url") or "")
    return int(m.group(1)) if m else None


# --------------------------------------------------------------------------
# Reading a dry-run CSV (shared by rename.py and tag.py)
# --------------------------------------------------------------------------

def _legacy_sanitize(name):
    """How the old rename.py cleaned names -- needed to find folders it already renamed."""
    for c in '/:*?"<>|':
        name = name.replace(c, "-")
    return name.strip()


def load_rows(csv_path):
    with open(csv_path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def duplicate_release_ids(rows):
    """Release ids that more than one 'auto' row points at."""
    from collections import Counter
    ids = Counter(release_id_from_row(r) for r in rows if r.get("decision") == "auto")
    return {rid for rid, n in ids.items() if rid and n > 1}


def target_folder_name(row):
    return safe_name(row["proposed_new_name"])


def find_release_folder(library, row):
    """Where the release is now: new name, old-style cleaned name, or original name."""
    from pathlib import Path
    proposed = row.get("proposed_new_name") or ""
    for name in (target_folder_name(row), _legacy_sanitize(proposed), proposed, row["original_folder"]):
        if name and (Path(library) / name).is_dir():
            return Path(library) / name
    return None
