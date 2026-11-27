"""
discogs_client.py

Small wrapper around the Discogs public REST API using `requests`.
Key/secret come from config.json (via common.load_config).

Auth: key+secret as query params is enough for the public endpoints used
here (/database/search, /releases/{id}, /masters/{id}).

Rate limiting: ~60 requests/min for key+secret. Requests are spaced 1.1s
apart and HTTP 429 backs off and retries.

Cache: every successful lookup is stored in reports/discogs_cache.sqlite and
reused for config discogs.cache_days (default 90), so re-runs cost no API
calls. Delete that file to force fresh lookups.

Usage:
    from discogs_client import search_release, get_release, describe_release
"""
import json
import os
import re
import sqlite3
import time
from urllib.parse import urlencode

import requests

from common import REPORTS_DIR, load_config

_BASE_URL = "https://api.discogs.com"
_MIN_REQUEST_INTERVAL = 1.1
_last_request_time = 0.0
CACHE_PATH = os.path.join(REPORTS_DIR, "discogs_cache.sqlite")
_db = None


def _cache():
    global _db
    if _db is None:
        os.makedirs(REPORTS_DIR, exist_ok=True)
        _db = sqlite3.connect(CACHE_PATH)
        _db.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, fetched REAL, body TEXT)")
    return _db


def _throttle():
    global _last_request_time
    elapsed = time.time() - _last_request_time
    if elapsed < _MIN_REQUEST_INTERVAL:
        time.sleep(_MIN_REQUEST_INTERVAL - elapsed)
    _last_request_time = time.time()


def _request(path, params, max_retries=5):
    """GET with cache, throttle and 429 backoff."""
    cfg = load_config()["discogs"]
    key = path + "?" + urlencode(sorted(params.items()))
    max_age = float(cfg.get("cache_days", 90)) * 86400
    row = _cache().execute("SELECT fetched, body FROM cache WHERE key=?", (key,)).fetchone()
    if row and time.time() - row[0] < max_age:
        return json.loads(row[1])

    full = dict(params, key=cfg["consumer_key"], secret=cfg["consumer_secret"])
    headers = {"User-Agent": cfg.get("user_agent", "DiscogsCollectionTool/1.0")}
    for attempt in range(max_retries):
        _throttle()
        resp = requests.get(f"{_BASE_URL}{path}", params=full, headers=headers, timeout=30)
        if resp.status_code == 429:
            time.sleep(2.0 * (attempt + 1))
            continue
        resp.raise_for_status()
        data = resp.json()
        _cache().execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, time.time(), json.dumps(data)))
        _cache().commit()
        return data
    resp.raise_for_status()
    return resp.json()


def search_release(query=None, catno=None, per_page=5):
    """/database/search for releases. query and/or catno."""
    params = {"type": "release", "per_page": per_page}
    if query:
        params["q"] = query
    if catno:
        params["catno"] = catno
    return _request("/database/search", params)


def get_release(release_id):
    return _request(f"/releases/{int(release_id)}", {})


def get_master(master_id):
    return _request(f"/masters/{int(master_id)}", {})


# --------------------------------------------------------------------------
# Turning a release into the fields the rest of the tool uses
# --------------------------------------------------------------------------

def _clean_artist(name):
    return re.sub(r"\s*\(\d+\)$", "", (name or "").strip())  # "Reset (2)" -> "Reset"


def join_artists(artists):
    out = ""
    for a in artists or []:
        # anv = name as credited on this release (what the release page shows)
        out += _clean_artist(a.get("anv") or a.get("name"))
        j = (a.get("join") or "").strip()
        if j:
            out += ", " if j == "," else f" {j} "
    return out.strip(" ,")


def parse_duration(text):
    """'5:32' or '1:02:03' -> seconds, '' -> None."""
    if not text:
        return None
    try:
        secs = 0
        for part in text.strip().split(":"):
            secs = secs * 60 + int(part)
        return secs
    except ValueError:
        return None


def flat_tracks(tracklist):
    """Real tracks only: headings dropped, index tracks expanded into their sub-tracks."""
    out = []
    for t in tracklist or []:
        kind = t.get("type_", "track")
        if kind == "track":
            out.append(t)
        elif kind == "index":
            out.extend(s for s in t.get("sub_tracks") or [] if s.get("type_", "track") == "track")
    return out


def describe_release(release_id):
    """
    Everything naming and tagging need, from one release (+ its master for the year):
      id, master_id, artist, title, catalog (None if Discogs says 'none'), label,
      year (master's original year, else the release's), year_source,
      styles (list), uri, tracks [{position, title, artist, duration}]
    """
    r = get_release(release_id)
    artist = join_artists(r.get("artists"))
    labels = r.get("labels") or [{}]
    catno = (labels[0].get("catno") or "").strip()
    if catno.lower() == "none":
        catno = ""

    year, year_source = None, None
    if r.get("master_id"):
        try:
            my = get_master(r["master_id"]).get("year")
            if my:
                year, year_source = str(my), "master"
        except requests.HTTPError:
            pass
    if not year and r.get("year"):
        year, year_source = str(r["year"]), "release"

    tracks = []
    for i, t in enumerate(flat_tracks(r.get("tracklist")), 1):
        tracks.append({
            "position": (t.get("position") or "").strip() or f"{i:02d}",
            "title": (t.get("title") or "").strip(),
            "artist": join_artists(t.get("artists")) or artist,
            "duration": parse_duration(t.get("duration")),
        })

    return {
        "id": r["id"],
        "master_id": r.get("master_id") or "",
        "artist": artist,
        "title": (r.get("title") or "").strip(),
        "catalog": catno or None,
        "label": _clean_artist(labels[0].get("name")),
        "year": year,
        "year_source": year_source,
        "styles": r.get("styles") or [],
        "uri": r.get("uri") or f"https://www.discogs.com/release/{r['id']}",
        "tracks": tracks,
    }


if __name__ == "__main__":
    d = describe_release(132842)
    print({k: v for k, v in d.items() if k != "tracks"})
    for t in d["tracks"]:
        print(" ", t)
