#!/usr/bin/env python3
"""
scan.py -- fill library.db: club-ready check + tempo drift + key, energy, intro/outro, vocal guess,
waveform and fingerprint (features.py) for every track in a folder.

READ-ONLY for your music: files are only read (ffmpeg decodes into memory), nothing is
moved, renamed or re-tagged. The only thing written is library.db (+ a CSV snapshot).

    python scripts/scan.py "<folder>"                # check + drift
    python scripts/scan.py "<folder>" --no-drift     # check only (quicker first pass)
    python scripts/scan.py "<folder>" --workers 6    # more files in parallel

<folder> is a folder of release folders (your USB / Soulseek folder) or one release folder.

Each file is analysed once. Next time only new or changed files are analysed, so a
re-scan of a big library takes seconds. Renamed or moved files are recognised (same
size and date, or the same decoded audio), so their results and playlist entries follow.

Club-ready verdict per track:
  ready       check PASS and it plays on the target CDJ (config.json -> target_cdj)
  ready_warn  plays, but has warnings (low bitrate, possible fake lossless, silence...)
  convert     audio is fine but the CDJ can't play the format (FLAC/ALAC/hi-res) -> AIFF later
  not_ready   check FAIL (decode errors, cut short, unreadable)
"""
import argparse
import csv
import json
import os
import shutil
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed

import check                     # existing check.py: analyse_file / evaluate / find_releases
import drift
import features
import key as keymod
from common import REPORTS_DIR, load_config, nfc
from tools import ffmpeg_problem
import library_db as L


# --------------------------------------------------------------------------
# Tags (read only)
# --------------------------------------------------------------------------

def read_all_tags(path):
    from audio_tags import read_tags
    out = {k: "" for k in ("artist", "title", "album", "label", "year", "genre", "grouping", "tag_key")}
    out["tag_bpm"] = None
    out["artwork"] = folder_art(path)
    try:
        t = read_tags(path)
        for k in ("artist", "title", "album", "label", "year"):
            out[k] = t.get(k) or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        import mutagen
        from mutagen.id3 import ID3
        from mutagen.mp4 import MP4
        f = mutagen.File(path)
        tags = getattr(f, "tags", None)
        if tags is None:
            return out

        def first(v):
            if isinstance(v, (list, tuple)):
                v = v[0] if v else ""
            return str(v).strip() if v is not None else ""

        embedded = False
        if isinstance(tags, ID3):
            g = lambda k: first(tags[k].text) if k in tags else ""  # noqa: E731
            out["genre"], out["grouping"], bpm = g("TCON"), g("TIT1") or g("GRP1"), g("TBPM")
            out["tag_key"] = g("TKEY")
            embedded = bool(tags.getall("APIC"))
        elif isinstance(f, MP4):
            out["genre"], out["grouping"] = first(tags.get("\xa9gen")), first(tags.get("\xa9grp"))
            bpm = first(tags.get("tmpo"))
            k = tags.get("----:com.apple.iTunes:initialkey") or tags.get("----:com.apple.iTunes:KEY")
            out["tag_key"] = (bytes(k[0]).decode("utf-8", "ignore").strip() if k else "")
            embedded = bool(tags.get("covr"))
        else:
            g = lambda k: first(tags.get(k)) if hasattr(tags, "get") else ""  # noqa: E731
            out["genre"], out["grouping"], bpm = g("genre"), g("grouping"), g("bpm")
            out["tag_key"] = g("initialkey") or g("key") or g("INITIALKEY")
            embedded = bool(getattr(f, "pictures", None)) or bool(g("metadata_block_picture"))
        if embedded:
            out["artwork"] = "embedded"
        try:
            out["tag_bpm"] = float(bpm) if bpm else None
        except ValueError:
            pass
    except Exception:  # noqa: BLE001
        pass
    return {k: (nfc(v) if isinstance(v, str) else v) for k, v in out.items()}


def folder_art(path):
    """'folder' if the track's folder has an image next to it (cover.jpg etc.), else 'missing'."""
    try:
        for f in os.listdir(os.path.dirname(path)):
            if os.path.splitext(f.lower())[1] in (".jpg", ".jpeg", ".png", ".webp") and not f.startswith("._"):
                return "folder"
    except OSError:
        pass
    return "missing"


# --------------------------------------------------------------------------
# Worker (runs in a separate process)
# --------------------------------------------------------------------------

def work(path, do_check, do_drift, silence_dbfs, drift_cfg, do_feat=False):
    out = {"path": path, "tags": read_all_tags(path)}
    if do_check:
        try:
            out["raw"] = check.analyse_file(path, silence_dbfs)
        except Exception as e:  # noqa: BLE001
            out["raw"] = {"version": check.ANALYSIS_VERSION, "probe_error": f"analysis crashed: {e}"}
    x = None
    if do_drift or do_feat:            # decode once, share it between drift and the features
        try:
            x = drift.decode_mono(path, (drift_cfg or {}).get("max_minutes", 20))
        except Exception as e:  # noqa: BLE001
            x, err = None, str(e)
    if do_drift:
        try:
            if x is None:
                raise RuntimeError(err)
            out["drift"] = drift.analyse(path, drift_cfg, x=x)
        except Exception as e:  # noqa: BLE001
            out["drift"] = {"drift_version": drift.DRIFT_VERSION, "drift_class": "error",
                            "note": f"drift analysis crashed: {e}"}
    if do_feat:
        try:
            if x is None:
                raise RuntimeError(err)
            bpm = (out.get("drift") or {}).get("bpm") or (do_feat if isinstance(do_feat, float) else None)
            out["feat"] = features.analyse(path, x=x, bpm=bpm)
        except Exception as e:  # noqa: BLE001
            out["feat"] = {"features_version": features.FEATURES_VERSION, "note": f"crashed: {e}"}
    return out


# --------------------------------------------------------------------------
# Turning results into DB columns
# --------------------------------------------------------------------------

EXT_FORMATS = {".flac": "FLAC", ".mp3": "MP3", ".m4a": "AAC", ".mp4": "AAC", ".aac": "AAC",
               ".wav": "WAV", ".wave": "WAV", ".aif": "AIFF", ".aiff": "AIFF", ".aifc": "AIFF",
               ".ogg": "OGG", ".opus": "OPUS", ".alac": "ALAC", ".wv": "WAVPACK", ".ape": "APE"}


def format_from_ext(path):
    """Fallback when ffprobe couldn't read the file, so the format never shows as '?'."""
    ext = os.path.splitext(path)[1].lower()
    return EXT_FORMATS.get(ext, ext.lstrip(".").upper() or None)


def check_fields(raw, ccfg):
    ev = check.evaluate(raw, ccfg)
    d = raw.get("decode") or {}
    sr = raw.get("sample_rate") or 0
    dur = d.get("frames", 0) / sr if sr and d.get("frames") else None
    status = ev.get("status")
    return {
        "format": raw.get("format") or format_from_ext(raw.get("_path", "")), "codec": raw.get("codec"),
        "sample_rate": raw.get("sample_rate"), "bit_depth": raw.get("bit_depth"),
        "bitrate_kbps": raw.get("bitrate_kbps"), "channels": raw.get("channels"),
        "duration_s": round(dur, 2) if dur else None,
        "audio_md5": d.get("pcm_md5"),
        "check_status": status, "check_problems": ev.get("problems"), "check_notes": ev.get("notes"),
        "cdj": ev.get("cdj"), "cdj_reason": ev.get("cdj_reason"),
        "lossless_check": ev.get("lossless_check"),
        "cutoff_khz": ev.get("cutoff_khz") or None,
        "lufs": ev.get("lufs") if ev.get("lufs") != "" else None,
        "true_peak": ev.get("true_peak_dbtp") if ev.get("true_peak_dbtp") != "" else None,
        "club": L.club_verdict(status, ev.get("cdj")),
    }


def drift_fields(dr):
    return {
        "bpm": dr.get("bpm"), "drift_class": dr.get("drift_class"),
        "grid_off_ms": dr.get("grid_off_ms"), "grid_max_ms": dr.get("grid_max_ms"),
        "jitter_ms": dr.get("jitter_ms"), "bpm_min": dr.get("bpm_min"), "bpm_max": dr.get("bpm_max"),
        "beat_clarity": dr.get("clarity"), "drift_note": dr.get("note"),
        "drift_regions": L.jdump(dr.get("regions")), "drift_curve": L.jdump(dr.get("curve")),
        "bpm_curve": L.jdump(dr.get("bpm_curve")),
        "drift_version": dr.get("drift_version"), "drifted": L.now(),
    }


HAVE_FPCALC = bool(shutil.which("fpcalc"))


def feature_fields(ft, tag_key):
    """Key: a key tag in the file wins (Mixed In Key / Beatport / rekordbox wrote it), else detected."""
    f = {"features_version": None if str(ft.get("note", "")).startswith("crashed") else ft.get("features_version"),
         "featured": L.now(),
         "key_detected": ft.get("key_camelot"), "key_conf": ft.get("key_conf")}
    cam, name = keymod.parse_key(tag_key)
    if cam:
        f.update(key_camelot=cam, key_name=name, key_source="tag")
    elif ft.get("key_camelot"):
        f.update(key_camelot=ft["key_camelot"], key_name=ft.get("key_name"), key_source="detected")
    else:
        f.update(key_camelot=None, key_name=None, key_source=None)
    for k in ("energy", "first_beat_s", "first_downbeat_s", "intro_bars", "intro_s", "intro_end_s",
              "outro_bars", "outro_s", "outro_start_s", "vocal", "vocal_score", "fingerprint", "fp_duration"):
        v = ft.get(k)
        f[k] = v.item() if hasattr(v, "item") else v
    f["energy_detail"] = L.jdump(ft.get("energy_detail"))
    f["waveform"] = L.jdump(ft.get("waveform")) if ft.get("waveform") else None
    return f


def reevaluate(db, row, ccfg):
    try:
        raw = json.loads(row["check_raw"])
        raw["_path"] = row["path"]
        f = check_fields(raw, ccfg)
    except Exception:  # noqa: BLE001
        return
    keys = ("check_status", "check_problems", "check_notes", "club", "cdj", "cdj_reason", "lossless_check")
    new = {k: f.get(k) for k in keys}
    if any((row[k] or None) != (new[k] or None) for k in keys):
        L.update_track(db, row["id"], new)


def still_there(p, waits=(0.5, 1, 2)):
    """A file can vanish for a moment on a busy USB/FAT32 drive: look again before giving up."""
    for w in (0,) + waits:
        if w:
            time.sleep(w)
        if os.path.exists(p):
            return True
    return False


def drive_ok(folder):
    try:
        os.listdir(folder)
        return True
    except OSError:
        return False


def under(path, root):
    root = root.rstrip(os.sep) + os.sep
    return path.startswith(root)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Read-only scan into library.db (check + drift).")
    ap.add_argument("folder")
    ap.add_argument("--no-drift", action="store_true", help="skip the tempo drift analysis")
    ap.add_argument("--workers", type=int, help="files analysed in parallel (default: config check.workers)")
    ap.add_argument("--recheck", action="store_true", help="analyse everything again")
    ap.add_argument("--no-features", action="store_true",
                    help="skip key / energy / intro-outro / vocal / waveform / fingerprint")
    args = ap.parse_args()

    problem = ffmpeg_problem()
    if problem:
        sys.exit("Can't scan: " + problem)

    ccfg = check.load_config()
    cfg = load_config()
    drift_cfg = cfg.get("drift") or {}
    folder = os.path.abspath(os.path.expanduser(args.folder))
    if not os.path.isdir(folder):
        sys.exit(f"Not a folder: {folder}")

    silence = ccfg["check"]["silence_threshold_dbfs"]
    check_key = f"v{check.ANALYSIS_VERSION}|sil{silence}"
    releases, lib_root = check.find_releases(folder, ccfg["quarantine"])
    db = L.connect()

    # Anything under this folder that has disappeared since last time
    gone_tracks = {}
    for r in db.execute("SELECT * FROM tracks"):
        if under(r["path"], folder) or r["path"] == folder:
            if not os.path.exists(r["path"]):
                gone_tracks[r["id"]] = r
    by_sizemtime = defaultdict(list)
    for r in gone_tracks.values():
        by_sizemtime[(r["size"], round(r["mtime"] or 0, 3))].append(r)
    gone_md5 = defaultdict(list)
    for r in gone_tracks.values():
        if r["audio_md5"]:
            gone_md5[r["audio_md5"]].append(r)

    moved_from = defaultdict(Counter)   # new release path -> Counter(old release id)
    todo = []                           # (path, release_path, track_id or None, do_check, do_drift)
    file_release = {}
    n_files = 0
    for rel in releases:
        for p in check.audio_files(rel):
            n_files += 1
            file_release[p] = rel
            try:
                st = os.stat(p)
            except OSError:
                continue
            row = db.execute("SELECT * FROM tracks WHERE path=?", (p,)).fetchone()
            if row is None:
                cands = by_sizemtime.get((st.st_size, round(st.st_mtime, 3))) or []
                if cands:  # renamed / moved, contents untouched
                    old = cands.pop()
                    gone_tracks.pop(old["id"], None)
                    moved_from[rel][old["release_id"]] += 1
                    L.update_track(db, old["id"], {"path": p, "file": nfc(os.path.relpath(p, rel)), "missing": 0})
                    row = db.execute("SELECT * FROM tracks WHERE id=?", (old["id"],)).fetchone()
            changed = row is None or row["size"] != st.st_size or abs((row["mtime"] or 0) - st.st_mtime) > 1e-3
            # Results from a run where ffmpeg itself was broken don't count: redo them.
            bad_check = row is not None and row["check_status"] == "FAIL" and \
                (row["check_problems"] or "").startswith("can't read file")
            bad_drift = row is not None and (row["drift_class"] == "error" or
                                             row["drift_note"] == "less than 30 s of audio")
            need_check = args.recheck or changed or bad_check or row["check_version"] != check_key
            need_drift = not args.no_drift and (args.recheck or changed or bad_drift or
                                                row["drift_version"] != drift.DRIFT_VERSION)
            need_feat = not args.no_features and (args.recheck or changed or
                                                  row["features_version"] != features.FEATURES_VERSION or
                                                  (HAVE_FPCALC and not row["fingerprint"]))
            if row is not None and not need_check and row["check_raw"]:
                reevaluate(db, row, ccfg)   # improved rules apply to stored results without re-reading the file
            if need_check or need_drift or need_feat:
                todo.append((p, rel, row["id"] if row else None, need_check, need_drift, need_feat))
    db.commit()

    # Releases whose folder was renamed: keep their Discogs data, just update the path.
    for rel in releases:
        if moved_from.get(rel):
            old_id, _ = moved_from[rel].most_common(1)[0]
            old = db.execute("SELECT * FROM releases WHERE id=?", (old_id,)).fetchone()
            if old and not os.path.exists(old["path"]):
                merge_release_path(db, old_id, rel, lib_root)
    rel_ids = {}
    for rel in releases:
        rel_ids[rel] = L.upsert_release(db, rel, name=nfc(os.path.basename(rel)), library=lib_root, missing=0)
    db.commit()

    print(f"{len(releases)} release(s), {n_files} audio file(s) in {folder}")
    n_topup = sum(1 for t in todo if t[5] and not t[3] and not t[4])
    print(f"Target player: {ccfg['target']}.  {n_files - len(todo)} file(s) already up to date, "
          f"{len(todo)} to analyse{' (no drift)' if args.no_drift else ''}"
          f"{f', of which {n_topup} only need the new key/energy/etc. fields' if n_topup else ''}.")
    if not args.no_features and not HAVE_FPCALC:
        print("Note: fpcalc not found, so no duplicate fingerprints this time (fix: brew install chromaprint).")
    print("Read-only: your music files are not changed.\n")

    workers = max(1, args.workers or int(ccfg["check"].get("workers", 4)))
    t0 = time.time()
    done = 0
    drive_lost = False
    skipped_in_a_row = 0
    if todo:
        with ProcessPoolExecutor(max_workers=workers) as ex:
            # top-ups (only the new fields) first: they're quick, so the app fills in fast
            todo.sort(key=lambda t: (t[3] or t[4]))
            bpms = {}
            for t in todo:
                if t[2] is not None and not t[4]:
                    r = db.execute("SELECT bpm FROM tracks WHERE id=?", (t[2],)).fetchone()
                    bpms[t[0]] = float(r["bpm"]) if r and r["bpm"] else None
            futs = {ex.submit(work, p, nc, nd, silence, drift_cfg,
                              (bpms.get(p) or True) if nf else False): (p, rel, tid, nc, nd)
                    for p, rel, tid, nc, nd, nf in todo}
            for fut in as_completed(futs):
                p, rel, tid, nc, nd = futs[fut]
                done += 1
                if not still_there(p):
                    if not drive_ok(folder) or skipped_in_a_row >= 5:
                        drive_lost = True
                        print(f"\nSTOPPED at {done} of {len(todo)}: the drive or folder disappeared "
                              f"(disconnected, or the Mac went to sleep).\n"
                              f"Everything analysed so far is saved. Plug the drive back in (straight into "
                              f"the Mac if you can) and press Scan again: it carries on from here.", flush=True)
                        for f in futs:
                            f.cancel()
                        break
                    skipped_in_a_row += 1
                    print(f"  [{done}/{len(todo)}] skipped, file moved or renamed during the scan: "
                          f"{nfc(os.path.basename(p))}", flush=True)
                    continue
                skipped_in_a_row = 0
                try:
                    res = fut.result()
                except Exception as e:  # noqa: BLE001
                    res = {"path": p, "tags": {},
                           "raw": {"version": check.ANALYSIS_VERSION, "probe_error": f"analysis crashed: {e}"}}
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                fields = {"size": st.st_size, "mtime": st.st_mtime, "missing": 0,
                          "file": nfc(os.path.relpath(p, rel)), "release_id": rel_ids[rel]}
                fields.update(res.get("tags") or {})
                if "raw" in res:
                    res["raw"]["_path"] = p
                    fields.update(check_fields(res["raw"], ccfg))
                    fields.update(check_raw=json.dumps(res["raw"]), check_version=check_key, checked=L.now())
                if "drift" in res:
                    fields.update(drift_fields(res["drift"]))
                if "feat" in res:
                    fields.update(feature_fields(res["feat"], (res.get("tags") or {}).get("tag_key")))
                if tid is None and fields.get("audio_md5") in gone_md5 and gone_md5[fields["audio_md5"]]:
                    old = gone_md5[fields["audio_md5"]].pop()   # same audio, renamed + retagged
                    gone_tracks.pop(old["id"], None)
                    moved_from[rel][old["release_id"]] += 1
                    tid = old["id"]
                    fields["path"] = p
                if tid is None:
                    fields["path"] = p
                    L.insert_track(db, fields)
                else:
                    L.update_track(db, tid, fields)
                db.commit()
                el = time.time() - t0
                eta = el / done * (len(todo) - done)
                club = fields.get("club") or ""
                dcls = fields.get("drift_class") or ""
                print(f"  [{done}/{len(todo)}  ~{eta / 60:.0f} min left] {club:10} {dcls:13} "
                      f"{nfc(os.path.basename(rel))[:40]} / {nfc(os.path.basename(p))[:45]}", flush=True)

    # Late merges (files renamed AND retagged were only recognised by their audio)
    for rel in releases:
        if moved_from.get(rel):
            old_id, _ = moved_from[rel].most_common(1)[0]
            old = db.execute("SELECT * FROM releases WHERE id=?", (old_id,)).fetchone()
            if old and old["path"] != rel and not os.path.exists(old["path"]):
                merge_release_path(db, old_id, rel, lib_root)

    if drive_lost or not drive_ok(folder):
        # Don't mark anything missing when the drive itself went away
        db.commit()
        summary(db, folder)
        print("\nSTOPPED early: the drive disappeared. Plug it back in and press Scan again to carry on.")
        sys.exit(2)

    # Whatever is still gone is marked missing (kept, so playlists don't silently lose it)
    for tid in gone_tracks:
        db.execute("UPDATE tracks SET missing=1 WHERE id=?", (tid,))
    for r in db.execute("SELECT id, path FROM releases").fetchall():
        if (under(r["path"], folder) or r["path"] == folder) and not os.path.isdir(r["path"]):
            db.execute("UPDATE releases SET missing=1 WHERE id=?", (r["id"],))
    db.commit()

    summary(db, folder)


def merge_release_path(db, old_id, new_path, lib_root):
    """Give the old release row (with its Discogs data) the new folder path."""
    clash = db.execute("SELECT id, discogs_id FROM releases WHERE path=? AND id<>?", (new_path, old_id)).fetchone()
    if clash:
        if clash["discogs_id"]:
            return  # both have data: leave it for a human, don't guess
        db.execute("UPDATE tracks SET release_id=? WHERE release_id=?", (old_id, clash["id"]))
        db.execute("DELETE FROM releases WHERE id=?", (clash["id"],))
    db.execute("UPDATE releases SET path=?, name=?, library=?, missing=0 WHERE id=?",
               (new_path, nfc(os.path.basename(new_path)), lib_root, old_id))
    db.commit()


def summary(db, folder):
    rows = [r for r in db.execute(
        "SELECT t.*, r.name AS release_name FROM tracks t LEFT JOIN releases r ON r.id=t.release_id "
        "WHERE t.missing=0") if r["path"].startswith(folder.rstrip(os.sep) + os.sep) or r["path"] == folder]
    clubs = Counter(r["club"] for r in rows)
    drifts = Counter(r["drift_class"] for r in rows if r["drift_class"])
    print(f"\nTracks in {folder}: {len(rows)}")
    for k in ("ready", "ready_warn", "convert", "not_ready"):
        print(f"  {L.CLUB_LABELS[k]:24} {clubs.get(k, 0)}")
    if drifts:
        print("Tempo: " + ", ".join(f"{k} {v}" for k, v in drifts.most_common()))

    os.makedirs(REPORTS_DIR, exist_ok=True)
    out = os.path.join(REPORTS_DIR, f"scan_{check.slug(os.path.basename(folder))}.csv")
    cols = ["release_name", "file", "club", "check_status", "check_problems", "cdj", "cdj_reason",
            "format", "sample_rate", "bit_depth", "bitrate_kbps", "duration_s", "lossless_check",
            "lufs", "true_peak", "bpm", "drift_class", "grid_off_ms", "jitter_ms", "bpm_min", "bpm_max",
            "drift_note", "artist", "title", "genre", "grouping", "path"]
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([r[c] if r[c] is not None else "" for c in cols])
    print(f"\nSnapshot: {out}")
    print("Done. Filter and build playlists in the app's Tracks tab.")


if __name__ == "__main__":
    main()
