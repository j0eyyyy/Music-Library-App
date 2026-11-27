#!/usr/bin/env python3
"""
rename.py -- rename release folders and their track files from a dry-run CSV.

    python3 scripts/rename.py <library_path> --csv reports/<name>.csv            # preview
    python3 scripts/rename.py <library_path> --csv reports/<name>.csv --apply    # do it

Options: --folders-only / --tracks-only

Folders:  [CATALOG] Artist - Title [Year]   (the CSV's proposed_new_name)
Tracks:   Position Artist - Title.ext        (Discogs positions: A1, B2, 01 ...)

Safety:
  - Only rows with decision == "auto". Two auto rows pointing at the same
    Discogs release are both skipped (decide in review.py).
  - Never overwrites: if the new name is taken, that item is skipped and flagged.
  - Track files are only renamed when every file can be paired with its Discogs
    track (same count, and durations or titles agree). Otherwise the folder's
    tracks are left alone and the reason is reported.
  - Preview writes reports/rename_preview.csv (replaced each preview).
  - --apply appends every rename, skip and error to reports/change_log.csv.
  - All names are Unicode NFC with macOS/exFAT-illegal characters removed.
"""
import argparse
import csv
import os
import sys
from pathlib import Path

from audio_tags import list_audio_files, map_files_to_tracks
from common import (REPORTS_DIR, duplicate_release_ids, find_release_folder, load_config, load_rows,
                    log_change, nfc, release_id_from_row, target_folder_name, track_filename)
from discogs_client import describe_release


def _same_entry(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def plan_folder(library, row):
    """Returns (src, dst, status, note). status: rename / unchanged / done / conflict / missing."""
    src = library / row["original_folder"]
    dst = library / target_folder_name(row)
    if not src.is_dir():
        current = find_release_folder(library, row)
        if current is None:
            return src, dst, "missing", "folder not found under original or new name"
        if nfc(current.name) == nfc(dst.name):
            return current, dst, "done", "already renamed"
        src = current
    if nfc(src.name) == nfc(dst.name) and src.name == dst.name:
        return src, dst, "unchanged", "name already correct"
    if dst.exists() and not _same_entry(src, dst):
        return src, dst, "conflict", "a folder with the new name already exists"
    return src, dst, "rename", ""


def plan_tracks(folder, row, tolerance):
    """Returns ([(src, dst, status, note)], problem)."""
    rid = release_id_from_row(row)
    if not rid:
        return [], "no Discogs release id in CSV"
    try:
        rel = describe_release(rid)
    except Exception as exc:  # noqa: BLE001
        return [], f"Discogs lookup failed: {exc}"
    pairs, _how, problem = map_files_to_tracks(list_audio_files(folder), rel["tracks"], tolerance)
    if not pairs:
        return [], problem
    plans, taken = [], set()
    for p, t in pairs:
        dst = p.with_name(track_filename(t["position"], t["artist"], t["title"], p.suffix))
        if p.name == dst.name:
            plans.append((p, dst, "unchanged", ""))
        elif (dst.exists() and not _same_entry(p, dst)) or dst in taken:
            plans.append((p, dst, "conflict", "a file with the new name already exists"))
        else:
            plans.append((p, dst, "rename", ""))
        taken.add(dst)
    return plans, ""


def main():
    ap = argparse.ArgumentParser(description="Rename release folders and track files (preview by default).")
    ap.add_argument("library_path")
    ap.add_argument("--csv", required=True, help="dry-run CSV to apply")
    ap.add_argument("--apply", action="store_true", help="actually rename (default: preview)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--folders-only", action="store_true")
    g.add_argument("--tracks-only", action="store_true")
    args = ap.parse_args()

    library = Path(args.library_path).resolve()
    if not Path(args.csv).exists():
        sys.exit(f"CSV not found: {args.csv}")
    rows = load_rows(args.csv)
    dupes = duplicate_release_ids(rows)
    tol = load_config()["matching"]["track_duration_tolerance"]
    report = []  # (kind, source, destination, outcome, note)
    counts = {}

    def record(kind, src, dst, status, note=""):
        if status == "rename":
            if args.apply:
                try:
                    os.rename(src, dst)
                    status = "renamed"
                except OSError as exc:
                    status, note = "error", str(exc)
            else:
                status = "would-rename"
        report.append((kind, str(src), str(dst), status, note))
        counts[(kind, status)] = counts.get((kind, status), 0) + 1
        if args.apply and status not in ("unchanged", "done"):
            result = {"renamed": "OK", "error": "ERROR"}.get(status, "SKIPPED")
            log_change("rename.py", f"rename-{kind}", src, dst, result, note or status)

    for row in rows:
        if row.get("decision") != "auto":
            counts[("folder", "skipped-review")] = counts.get(("folder", "skipped-review"), 0) + 1
            continue
        if release_id_from_row(row) in dupes:
            record("folder", library / row["original_folder"], "", "duplicate",
                   "another folder matches the same Discogs release -- decide in review.py")
            continue

        folder = find_release_folder(library, row)
        if not args.tracks_only:
            src, dst, status, note = plan_folder(library, row)
            record("folder", src, dst, status, note)
            if status == "conflict" or status == "missing":
                continue
            folder = dst if (args.apply and status == "rename" and dst.is_dir()) else src
        if args.folders_only or folder is None:
            continue

        plans, problem = plan_tracks(folder, row, tol)
        if problem:
            record("tracks", folder, "", "tracks-left-alone", problem)
        for src, dst, status, note in plans:
            record("track", src, dst, status, note)

    out = Path(REPORTS_DIR) / "rename_preview.csv"
    if not args.apply:
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["kind", "source", "destination", "outcome", "note"])
            w.writerows(report)

    print("APPLIED" if args.apply else "PREVIEW -- nothing changed")
    for (kind, status), n in sorted(counts.items()):
        print(f"  {kind:7} {status:18} {n}")
    for kind, src, dst, status, note in report:
        if status in ("conflict", "missing", "duplicate", "error", "tracks-left-alone"):
            print(f"  !! {Path(src).name}: {note}")
    print(f"Log: {Path(REPORTS_DIR) / 'change_log.csv'}" if args.apply else f"Preview: {out}")


if __name__ == "__main__":
    main()
