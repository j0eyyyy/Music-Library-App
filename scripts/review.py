#!/usr/bin/env python3
"""
review.py -- go through the "review" rows of a dry-run CSV and decide each one.

    python3 scripts/review.py <library_path> --csv reports/<name>.csv

For each review row you see the folder, why it needs a look, and the best
Discogs matches with their confidence. Then type:
    1, 2, 3 ...        pick that match
    a Discogs release id or URL   use that release instead
    n                  not on Discogs / leave this folder alone (decision -> skip)
    Enter              decide later
    q                  save and quit

Picks become decision "auto" so rename.py and tag.py will act on them.
The CSV is copied to reports/backups/ before it is saved, and every decision
is appended to reports/change_log.csv. Changes no audio files or folders.
"""
import argparse
import csv
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from audio_tags import list_audio_files, map_files_to_tracks, read_tags
from common import REPORTS_DIR, find_release_folder, load_config, load_rows, log_change
from discogs_client import describe_release
from dry_run import FIELDNAMES, release_fields


def _mmss(s):
    return f"{int(s) // 60}:{int(s) % 60:02d}" if s else "?"


def show(row, folder, i, total):
    print("\n" + "=" * 78)
    print(f"[{i}/{total}] {row['original_folder']}")
    if row.get("notes"):
        print(f"  why: {row['notes']}")
    if folder:
        files = list_audio_files(folder)
        lens = ", ".join(_mmss(read_tags(p)["length"]) for p in files)
        print(f"  {len(files)} audio files: {lens}")
    if row.get("proposed_new_name"):
        print(f"  current best: {row['proposed_new_name']}  ({row.get('confidence')})")
    cands = json.loads(row.get("candidates") or "[]")
    for n, c in enumerate(cands, 1):
        print(f"  {n}. {c['confidence']:>3}  {c['name']}")
        print(f"         {c['why']}  https://www.discogs.com/release/{c['id']}")
    return cands


def save(csv_path, rows, fields):
    tmp = str(csv_path) + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, csv_path)


def main():
    ap = argparse.ArgumentParser(description="Decide the review rows of a dry-run CSV.")
    ap.add_argument("library_path")
    ap.add_argument("--csv", required=True)
    args = ap.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        sys.exit(f"CSV not found: {csv_path}")
    with open(csv_path, newline="", encoding="utf-8") as f:
        fields = list(csv.DictReader(f).fieldnames or [])
    fields += [c for c in FIELDNAMES if c not in fields]  # older CSVs gain the new columns
    rows = load_rows(csv_path)
    todo = [r for r in rows if r.get("decision") == "review"]
    if not todo:
        print("No review rows -- nothing to do.")
        return
    library = Path(args.library_path).resolve()
    tol = load_config()["matching"]["track_duration_tolerance"]

    backup = Path(REPORTS_DIR) / "backups" / f"{csv_path.stem}_{datetime.now():%Y%m%d-%H%M%S}.csv"
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(csv_path, backup)
    print(f"Backed up to {backup}")

    changed = 0
    for i, row in enumerate(todo, 1):
        folder = find_release_folder(library, row)
        cands = show(row, folder, i, len(todo))
        while True:
            ans = input("  choice [number / id / URL / n / Enter=later / q]: ").strip()
            if ans == "" or ans.lower() == "q":
                break
            if ans.lower() == "n":
                row["decision"] = "skip"
                row["notes"] = "; ".join(x for x in (row.get("notes"), "left alone in review.py") if x)
                log_change("review.py", "decide", row["original_folder"], "", "OK", "skip")
                changed += 1
                break
            if ans.isdigit() and 1 <= int(ans) <= len(cands):
                rid = cands[int(ans) - 1]["id"]
            else:
                m = re.search(r"(\d{3,})", ans)
                if not m:
                    print("  didn't understand that")
                    continue
                rid = int(m.group(1))
            try:
                rel = describe_release(rid)
            except Exception as exc:  # noqa: BLE001
                print(f"  couldn't fetch release {rid}: {exc}")
                continue
            row.update(release_fields(rel))
            if folder:
                pairs, how, problem = map_files_to_tracks(list_audio_files(folder), rel["tracks"], tol)
                row["track_check"] = f"ok ({how})" if pairs else problem
            row["decision"] = "auto"
            row["confidence"] = "picked"
            row["notes"] = f"picked in review.py ({datetime.now():%Y-%m-%d})"
            print(f"  -> {row['proposed_new_name']}   tracks: {row['track_check']}")
            log_change("review.py", "decide", row["original_folder"], rel["uri"], "OK", row["proposed_new_name"])
            changed += 1
            break
        save(csv_path, rows, fields)  # after every decision, so nothing is lost
        if ans.lower() == "q":
            break

    print(f"\n{changed} decision(s) saved to {csv_path}")
    print("Picked rows that share a release with another auto row are still skipped by rename/tag.")


if __name__ == "__main__":
    main()
