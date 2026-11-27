"""
audio_tags.py -- reading and writing tags, and lining files up with Discogs tracks.

Needs mutagen (already in the venv).

  list_audio_files(folder)          audio files in a release folder (and its subfolders)
  read_tags(path)                   the tags we care about + duration, any format
  guess_from_tags(files)            artist/title/year/catalog guess for matching
  map_files_to_tracks(files, tracks) pair each file with its Discogs track, or say why not
  write_tags(path, fields)          write tags in place (FLAC, MP3, WAV, AIFF, M4A, OGG, Opus)
"""
import re
from collections import Counter
from pathlib import Path

import mutagen
from mutagen.id3 import ID3, TALB, TCON, TDRC, TIT1, TIT2, TPE1, TPUB, TRCK, TXXX
from mutagen.mp4 import MP4, MP4FreeForm

from common import nfc

AUDIO_EXTS = {
    ".flac", ".mp3", ".m4a", ".mp4", ".aac", ".wav", ".wave", ".aif", ".aiff",
    ".aifc", ".alac", ".ogg", ".oga", ".opus", ".wv", ".ape", ".wma", ".dsf",
    ".dff", ".mp2", ".ac3", ".tta",
}
TAGGABLE_EXTS = {".flac", ".mp3", ".wav", ".wave", ".aif", ".aiff", ".aifc",
                 ".m4a", ".mp4", ".ogg", ".oga", ".opus"}


def _natural_key(s):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", s)]


def list_audio_files(folder):
    """Audio files under folder, skipping hidden and macOS '._' files, natural sort order."""
    folder = Path(folder)
    files = [p for p in folder.rglob("*")
             if p.is_file() and p.suffix.lower() in AUDIO_EXTS
             and not any(part.startswith(".") for part in p.relative_to(folder).parts)]
    return sorted(files, key=lambda p: _natural_key(str(p.relative_to(folder))))


def _first(v):
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    return str(v).strip()


def _num(v):
    m = re.match(r"\s*(\d+)", _first(v) if not isinstance(v, tuple) else str(v[0]))
    return int(m.group(1)) if m else None


def read_tags(path):
    """{artist, albumartist, album, title, year, label, catalog, tracknumber, discnumber, length}"""
    out = dict.fromkeys(["artist", "albumartist", "album", "title", "year", "label", "catalog"], "")
    out.update(tracknumber=None, discnumber=None, length=None)
    try:
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001 -- unreadable file: no tags, check.py reports damage
        return out
    if f is None:
        return out
    if getattr(f, "info", None) is not None:
        out["length"] = getattr(f.info, "length", None)
    t = f.tags
    if t is None:
        return out

    if isinstance(t, ID3):
        g = lambda k: _first(t[k].text) if k in t else ""  # noqa: E731
        out.update(artist=g("TPE1"), albumartist=g("TPE2"), album=g("TALB"), title=g("TIT2"),
                   year=g("TDRC") or g("TYER"), label=g("TPUB"), catalog=g("TXXX:CATALOGNUMBER"))
        out["tracknumber"] = _num(g("TRCK"))
        out["discnumber"] = _num(g("TPOS"))
    elif isinstance(f, MP4):
        g = lambda k: _first(t.get(k))  # noqa: E731
        out.update(artist=g("\xa9ART"), albumartist=g("aART"), album=g("\xa9alb"), title=g("\xa9nam"),
                   year=g("\xa9day"), label=g("----:com.apple.iTunes:LABEL"),
                   catalog=g("----:com.apple.iTunes:CATALOGNUMBER"))
        if t.get("trkn"):
            out["tracknumber"] = t["trkn"][0][0] or None
        if t.get("disk"):
            out["discnumber"] = t["disk"][0][0] or None
    else:  # Vorbis comments (FLAC, OGG, Opus) and other dict-like tags
        try:
            g = lambda k: _first(t.get(k))  # noqa: E731
            out.update(artist=g("artist"), albumartist=g("albumartist"), album=g("album"),
                       title=g("title"), year=g("date") or g("year"),
                       label=g("label") or g("organization") or g("publisher"),
                       catalog=g("catalognumber"))
            out["tracknumber"] = _num(g("tracknumber"))
            out["discnumber"] = _num(g("discnumber"))
        except Exception:  # noqa: BLE001 -- odd tag type, ignore
            pass
    m = re.search(r"(19|20)\d{2}", out["year"])
    out["year"] = m.group(0) if m else ""
    return out


def guess_from_tags(tag_list):
    """Most common album-level values across a release's files -> a guess dict for matcher."""
    def common(key):
        vals = [t[key] for t in tag_list if t.get(key)]
        return Counter(vals).most_common(1)[0][0] if vals else None

    artist = common("albumartist")
    if not artist:
        artists = {t["artist"] for t in tag_list if t.get("artist")}
        artist = "Various" if len(artists) > 2 else common("artist")
    return {"artist": artist, "title": common("album"), "year": common("year"),
            "catalog": common("catalog")}


# --------------------------------------------------------------------------
# Lining up files with Discogs tracks
# --------------------------------------------------------------------------

def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", nfc(s).lower()).strip()


def _title_seen(track_title, path, tags):
    """Does the file's tag title or file name show this Discogs title?"""
    want = _norm(track_title)
    if not want:
        return False
    have = " ".join([_norm(tags.get("title")), _norm(Path(path).stem)])
    if f" {want} " in f" {have} ":
        return True
    from difflib import SequenceMatcher
    return SequenceMatcher(None, want, _norm(tags.get("title")) or _norm(Path(path).stem)).ratio() >= 0.6


def _by_position(paths, tracks):
    """Files whose names contain vinyl-style positions (A1, B2, AA1) that match Discogs exactly."""
    positions = [t["position"] for t in tracks]
    if not all(re.search(r"[A-Za-z]", p) for p in positions) or len(set(positions)) != len(positions):
        return None
    order = {}
    for p in paths:
        hits = [pos for pos in positions
                if re.search(rf"(?<![A-Za-z0-9]){re.escape(pos)}(?![A-Za-z0-9])", p.stem)]
        if len(hits) != 1 or hits[0] in order:
            return None
        order[hits[0]] = p
    return [order[pos] for pos in positions]


def _by_tag_numbers(paths, tags):
    keys = [((t["discnumber"] or 1), t["tracknumber"]) for t in tags]
    if any(k[1] is None for k in keys) or len(set(keys)) != len(keys):
        return None
    return [p for _, p in sorted(zip(keys, paths), key=lambda kp: kp[0])]


def map_files_to_tracks(paths, tracks, tolerance):
    """
    Returns (pairs, how, problem). pairs = [(path, track), ...] in Discogs order, or None
    with problem explaining why the files can't be safely matched to tracks.
    """
    paths = list(paths)
    if len(paths) != len(tracks):
        return None, "", f"{len(paths)} audio files but Discogs lists {len(tracks)} tracks"
    if not paths:
        return None, "", "no audio files"
    tags = {p: read_tags(p) for p in paths}

    ordered, how = _by_position(paths, tracks), "positions in file names"
    if ordered is None:
        ordered, how = _by_tag_numbers(paths, [tags[p] for p in paths]), "track numbers in tags"
    if ordered is None:
        ordered, how = paths, "file name order"
    pairs = list(zip(ordered, tracks))

    timed = [(p, t) for p, t in pairs if t["duration"] and tags[p]["length"]]
    for p, t in timed:
        if abs(tags[p]["length"] - t["duration"]) > tolerance:
            return None, how, (f"'{p.name}' is {_mmss(tags[p]['length'])} but Discogs {t['position']} "
                               f"'{t['title']}' is {_mmss(t['duration'])}")
    if how != "positions in file names" and len(timed) < len(pairs):
        # Durations can't confirm every track -- the titles must.
        for p, t in pairs:
            if not (t["duration"] and tags[p]["length"]) and not _title_seen(t["title"], p, tags[p]):
                return None, how, (f"can't confirm '{p.name}' is {t['position']} '{t['title']}' "
                                   "(no duration on Discogs and the name/tags don't show the title)")
    return pairs, how, ""


def _mmss(secs):
    secs = int(round(secs))
    return f"{secs // 60}:{secs % 60:02d}"


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

def write_tags(path, fields):
    """
    fields: any of artist, title, album, label, catalog, year, tracknumber, genre, grouping.
    Only keys present (and not None) are written; other tags in the file are kept.
    Returns False for formats mutagen can't tag.
    """
    path = Path(path)
    ext = path.suffix.lower()
    if ext not in TAGGABLE_EXTS:
        return False
    f = mutagen.File(path)
    if f is None:
        return False
    v = {k: str(val) for k, val in fields.items() if val not in (None, "")}

    if isinstance(f, MP4):
        if f.tags is None:
            f.add_tags()
        t = f.tags
        simple = {"artist": "\xa9ART", "title": "\xa9nam", "album": "\xa9alb", "year": "\xa9day",
                  "genre": "\xa9gen", "grouping": "\xa9grp"}
        for k, atom in simple.items():
            if k in v:
                t[atom] = [v[k]]
        for k, name in (("label", "LABEL"), ("catalog", "CATALOGNUMBER")):
            if k in v:
                t[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(v[k].encode("utf-8"))]
        if "tracknumber" in v:
            t["trkn"] = [(int(v["tracknumber"]), 0)]
        f.save()
        return True

    if ext in (".flac", ".ogg", ".oga", ".opus"):
        if f.tags is None:
            f.add_tags()
        names = {"artist": "ARTIST", "title": "TITLE", "album": "ALBUM", "label": "LABEL",
                 "catalog": "CATALOGNUMBER", "year": "DATE", "tracknumber": "TRACKNUMBER",
                 "genre": "GENRE", "grouping": "GROUPING"}
        for k, name in names.items():
            if k in v:
                f.tags[name] = [v[k]]
        f.save()
        return True

    # MP3, WAV, AIFF: ID3 tags. Saved as ID3v2.3, which every DJ app reads.
    if f.tags is None:
        f.add_tags()
    t = f.tags
    frames = {"artist": TPE1, "title": TIT2, "album": TALB, "label": TPUB, "year": TDRC,
              "tracknumber": TRCK, "genre": TCON, "grouping": TIT1}
    for k, cls in frames.items():
        if k in v:
            t.setall(cls.__name__, [cls(encoding=3, text=[v[k]])])
    if "catalog" in v:
        t.setall("TXXX:CATALOGNUMBER", [TXXX(encoding=3, desc="CATALOGNUMBER", text=[v["catalog"]])])
    f.save(v2_version=3)
    return True
