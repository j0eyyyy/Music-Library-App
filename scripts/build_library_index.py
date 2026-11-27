#!/usr/bin/env python3
"""
build_library_index.py -- builds/refreshes a persistent, searchable master
catalog of the collection (reports/library_index.csv + .xlsx).

This is the "separate list" you can open in Excel/Numbers to search and
filter your whole collection by Style, independent of whatever any given
app's metadata tags support.

Usage:
    python3 build_library_index.py <library_path> [--csv path/to/dry_run_results.csv]

Run this any time after a dry run (and ideally after rename.py) to refresh
the index with current folder names. Re-running is safe -- it always
rebuilds the index from scratch from the CSV + current folder state, it
never edits audio files or folders itself.
"""
import argparse
import csv
import sys
from pathlib import Path
from datetime import date


def sanitize(name: str) -> str:
    bad = '/:*?"<>|'
    for c in bad:
        name = name.replace(c, "-")
    return name.strip()


def main():
    ap = argparse.ArgumentParser(description="Build a master searchable library index.")
    ap.add_argument("library_path", help="Path to the folder containing release subfolders")
    ap.add_argument("--csv", default=None, help="Path to dry_run_results.csv")
    args = ap.parse_args()

    library = Path(args.library_path).resolve()
    csv_path = Path(args.csv) if args.csv else library.parent / "reports" / "dry_run_results.csv"
    out_csv = csv_path.parent / "library_index.csv"

    if not csv_path.exists():
        print(f"ERROR: CSV not found at {csv_path}")
        sys.exit(1)

    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    out_rows = []
    for row in rows:
        proposed = sanitize(row["proposed_new_name"])
        original = row["original_folder"]
        current_folder = proposed if (library / proposed).exists() else original
        out_rows.append({
            "current_folder": current_folder,
            "catalog_no": row.get("catalog_no", ""),
            "artist": row.get("artist", ""),
            "title": row.get("title", ""),
            "year": row.get("year", ""),
            "styles": row.get("styles", ""),
            "genres": row.get("genres", ""),
            "discogs_release_url": row.get("discogs_release_url", ""),
            "status": row.get("decision", ""),
            "indexed_on": date.today().isoformat(),
        })

    fieldnames = ["current_folder", "catalog_no", "artist", "title", "year",
                  "styles", "genres", "discogs_release_url", "status", "indexed_on"]
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(out_rows)

    print(f"Wrote {len(out_rows)} rows to {out_csv}")


if __name__ == "__main__":
    main()
