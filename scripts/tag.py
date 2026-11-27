#!/usr/bin/env python3
"""
tag.py -- write Discogs tags into each release's audio files, in place.

    python3 scripts/tag.py <library_path> --csv reports/<name>.csv            # preview
    python3 scripts/tag.py <library_path> --csv reports/<name>.csv --apply    # write

Tags written (other tags already in the file are kept):
  Album, Label, Catalog #, Year (Discogs master's original year, else release year)
  Genre and Grouping: Discogs styles, e.g. "Deep House; Tech House"
                      (Discogs' broad genre such as "Electronic" is not used)
  Artist, Title, Track number: only when every file can be paired with its
                      Discogs track (same count, durations or titles agree);
                      otherwise these three are left alone and the reason reported.

Formats: FLAC, OGG, Opus (Vorbis comments), MP3, WAV, AIFF (ID3v2.3), M4A/MP4.
Anything else is skipped and reported.

Safety:
  - Only rows with decision == "auto"; two auto rows for the same release are skipped.
  - Preview writes reports/tag_preview.csv (replaced each preview).
  - --apply appends every file written, skipped or failed to reports/change_log.csv.
"""
import argparse
import csv
import sys
from pathlib import Path

from audio_tags import TAGGABLE_EXTS, list_audio_files, map_files_to_tracks, write_tags
from common import (REPORTS_DIR, duplicate_release_ids, find_release_folder, load_config, load_rows,
                    log_change, release_id_from_row)
from discogs_client import describe_release


def plan_release(folder, rel, tolerance):
    """Returns ([(path, fields)], problem-with-track-level-tags or '')."""
    files = list_audio_files(folder)
    styles = "; ".join(rel["styles"])
    base = {"album": rel["title"], "label": rel["label"], "catalog": rel["catalog"],
            "year": rel["year"], "genre": styles, "grouping": styles}
    pairs, _how, problem = map_files_to_tracks(files, rel["tracks"], tolerance)
    if pairs:
        return [(p, dict(base, artist=t["artist"], title=t["title"], tracknumber=i))
                for i, (p, t) in enumerate(pairs, 1)], ""
    return [(p, dict(base)) for p in files], problem


def _summary(fields):
    return "; ".join(f"{k}={v}" for k, v in fields.items() if v not in (None, ""))


def main():
    ap = argparse.ArgumentParser(description="Write Discogs tags (preview by default).")
    ap.add_argument("library_path")
    ap.add_argument("--csv", required=True, help="dry-run CSV")
    ap.add_argument("--apply", action="store_true", help="actually write tags (default: preview)")
    args = ap.parse_args()

    library = Path(args.library_path).resolve()
    if not Path(args.csv).exists():
        sys.exit(f"CSV not found: {args.csv}")
    rows = load_rows(args.csv)
    dupes = duplicate_release_ids(rows)
    tol = load_config()["matching"]["track_duration_tolerance"]
    report = []  # folder, file, outcome, detail
    counts = {}

    def note(folder, file, outcome, detail):
        report.append((folder, file, outcome, detail))
        counts[outcome] = counts.get(outcome, 0) + 1

    for row in rows:
        if row.get("decision") != "auto":
            counts["skipped-review"] = counts.get("skipped-review", 0) + 1
            continue
        rid = release_id_from_row(row)
        name = row["original_folder"]
        if rid in dupes:
            note(name, "", "skipped-duplicate", "another folder matches the same release")
            continue
        folder = find_release_folder(library, row)
        if folder is None:
            note(name, "", "skipped-missing", "folder not found")
            continue
        if not rid:
            note(folder.name, "", "skipped-no-release", "no Discogs release id in CSV")
            continue
        try:
            rel = describe_release(rid)
        except Exception as exc:  # noqa: BLE001
            note(folder.name, "", "error", f"Discogs lookup failed: {exc}")
            continue

        plans, problem = plan_release(folder, rel, tol)
        if problem:
            note(folder.name, "", "track-tags-left-alone", problem)
        for path, fields in plans:
            rel_name = str(path.relative_to(folder))
            if path.suffix.lower() not in TAGGABLE_EXTS:
                note(folder.name, rel_name, "skipped-format", f"can't tag {path.suffix} files")
                if args.apply:
                    log_change("tag.py", "tag", path, "", "SKIPPED", f"can't tag {path.suffix} files")
                continue
            if not args.apply:
                note(folder.name, rel_name, "would-tag", _summary(fields))
                continue
            try:
                ok = write_tags(path, fields)
                note(folder.name, rel_name, "tagged" if ok else "skipped-format", _summary(fields))
                log_change("tag.py", "tag", path, "", "OK" if ok else "SKIPPED", _summary(fields))
            except Exception as exc:  # noqa: BLE001
                note(folder.name, rel_name, "error", str(exc))
                log_change("tag.py", "tag", path, "", "ERROR", str(exc))

    out = Path(REPORTS_DIR) / "tag_preview.csv"
    if not args.apply:
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["folder", "file", "outcome", "detail"])
            w.writerows(report)

    print("APPLIED" if args.apply else "PREVIEW -- nothing changed")
    for k, n in sorted(counts.items()):
        print(f"  {k:22} {n}")
    for folder, file, outcome, detail in report:
        if outcome not in ("would-tag", "tagged"):
            print(f"  !! {folder} {file}: {detail}")
    print(f"Log: {Path(REPORTS_DIR) / 'change_log.csv'}" if args.apply else f"Preview: {out}")


if __name__ == "__main__":
    main()
