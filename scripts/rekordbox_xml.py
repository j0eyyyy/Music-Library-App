"""
rekordbox_xml.py -- write playlists as a rekordbox XML file (the format rekordbox imports
under "rekordbox xml" in its sidebar). Only writes the XML file; music files are untouched.
"""
import os
from urllib.parse import quote
from xml.sax.saxutils import quoteattr

KINDS = {"MP3": "MP3 File", "AAC": "M4A File", "ALAC": "M4A File", "WAV": "WAV File",
         "AIFF": "AIFF File", "FLAC": "FLAC File"}


def location(path):
    return "file://localhost" + quote(path, safe="/")


def _attrs(d):
    return " ".join(f"{k}={quoteattr(str(v))}" for k, v in d.items() if v not in (None, ""))


def tonality(t):
    """'A minor' -> 'Am', 'Db major' -> 'Db' (the classic notation rekordbox reads)."""
    name = (t.get("key_name") or "").strip()
    if not name:
        return ""
    note, _, mode = name.partition(" ")
    return note + ("m" if mode == "minor" else "")


def cue_lines(t):
    """Memory cues (Num=-1): first downbeat, end of intro, start of outro. Rough guesses."""
    out = []
    for name, k in (("First downbeat", "first_downbeat_s"), ("Intro end", "intro_end_s"),
                    ("Outro start", "outro_start_s")):
        if t.get(k) is not None:
            out.append(f'      <POSITION_MARK Name={quoteattr(name)} Type="0" Start="{float(t[k]):.3f}" Num="-1"/>')
    return out


def track_attrs(tid, t, comments=False):
    fmt = (t.get("format") or "").split(" ")[0]
    stem = os.path.splitext(os.path.basename(t["path"]))[0]
    br = t.get("bitrate_kbps")
    if not br and t.get("sample_rate") and t.get("bit_depth") and t.get("channels"):
        br = round(t["sample_rate"] * t["bit_depth"] * t["channels"] / 1000)
    a = {
        "TrackID": tid,
        "Name": t.get("title") or stem,
        "Artist": t.get("artist") or t.get("d_artist") or "",
        "Album": t.get("album") or t.get("d_title") or "",
        "Genre": t.get("style", ""),
        "Grouping": t.get("style", ""),
        "Label": t.get("d_label") or t.get("label") or "",
        "Year": t.get("d_year") or t.get("year") or "",
        "Kind": KINDS.get(fmt, f"{fmt} File" if fmt else ""),
        "Size": t.get("size") or "",
        "TotalTime": int(round(t["duration_s"])) if t.get("duration_s") else "",
        "AverageBpm": f"{t['bpm']:.2f}" if t.get("bpm") else (f"{t['tag_bpm']:.2f}" if t.get("tag_bpm") else ""),
        "Tonality": tonality(t),
        "SampleRate": t.get("sample_rate") or "",
        "BitRate": br or "",
        "Location": location(t["path"]),
    }
    if comments:
        bits = []
        if t.get("drift_class"):
            bits.append(f"Tempo {t['drift_class']}" + (f" ({t['grid_off_ms']:.0f}ms)" if t.get("grid_off_ms") else ""))
        if t.get("club") and t["club"] != "ready":
            bits.append({"ready_warn": "check warnings", "convert": "needs AIFF",
                         "not_ready": "FAILED check"}.get(t["club"], t["club"]))
        a["Comments"] = " | ".join(bits)
    return a


def write(out_path, tracks, lists, comments=False, cues=False):
    """
    tracks: {track_id: row dict}
    lists:  [(folder or None, playlist name, [track ids in order]), ...]
    """
    order = []
    seen = set()
    for _, _, ids in lists:
        for i in ids:
            if i in tracks and i not in seen:
                seen.add(i)
                order.append(i)
    key = {i: n + 1 for n, i in enumerate(order)}

    lines = ['<?xml version="1.0" encoding="UTF-8"?>', '<DJ_PLAYLISTS Version="1.0.0">',
             '  <PRODUCT Name="Discogs Library App" Version="1.0" Company=""/>',
             f'  <COLLECTION Entries="{len(order)}">']
    for i in order:
        cl = cue_lines(tracks[i]) if cues else []
        if cl:
            lines.append(f"    <TRACK {_attrs(track_attrs(key[i], tracks[i], comments))}>")
            lines += cl
            lines.append("    </TRACK>")
        else:
            lines.append(f"    <TRACK {_attrs(track_attrs(key[i], tracks[i], comments))}/>")
    lines.append("  </COLLECTION>")

    def node(name, ids, indent):
        ids = [i for i in ids if i in key]
        out = [f'{indent}<NODE Name={quoteattr(name)} Type="1" KeyType="0" Entries="{len(ids)}">']
        out += [f'{indent}  <TRACK Key="{key[i]}"/>' for i in ids]
        out.append(f"{indent}</NODE>")
        return out

    top = []        # (folder or None, ...) keeping first-seen order
    folders = {}
    for folder, name, ids in lists:
        if folder:
            if folder not in folders:
                folders[folder] = []
                top.append(("folder", folder))
            folders[folder].append((name, ids))
        else:
            top.append(("list", (name, ids)))
    lines.append("  <PLAYLISTS>")
    lines.append(f'    <NODE Type="0" Name="ROOT" Count="{len(top)}">')
    for kind, v in top:
        if kind == "list":
            lines += node(v[0], v[1], "      ")
        else:
            lines.append(f'      <NODE Type="0" Name={quoteattr(v)} Count="{len(folders[v])}">')
            for name, ids in folders[v]:
                lines += node(name, ids, "        ")
            lines.append("      </NODE>")
    lines.append("    </NODE>")
    lines.append("  </PLAYLISTS>")
    lines.append("</DJ_PLAYLISTS>")
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, out_path)
    rows = [tracks[i] for i in order]
    return {"tracks": len(order), "playlists": len(lists),
            "not_playable": sum(1 for t in rows if t.get("cdj") == "CONVERT"),
            "not_ready": sum(1 for t in rows if t.get("club") == "not_ready")}
