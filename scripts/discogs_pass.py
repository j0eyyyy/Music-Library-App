#!/usr/bin/env python3
"""
discogs_pass.py -- ID every release to Discogs and store it in library.db. Nothing is renamed.

Workflow:  scan (log)  ->  discogs_pass (ID)  ->  verify in the app  ->  rename later from verified IDs

    # 1. USB library: take the release IDs you already reviewed by hand (read-only, never rewritten)
    python scripts/discogs_pass.py "/Volumes/MyUSB" --from-csv reports/dry_run_results.csv

    # 2. Anything still without an ID: search Discogs the same way the renamer does
    #    (cleaned artist/title from parser.py + tags + track count + durations)
    python scripts/discogs_pass.py "/Volumes/MyUSB" --search

Both steps can be run together, and re-run any time: finished releases are skipped and every
Discogs call is cached in reports/discogs_cache.sqlite (respects Discogs' rate limit).

What gets stored per release: Discogs release ID, master ID, artist, title, label, catalog #,
year (master's original year first), styles, Discogs link, the folder name it *would* get,
how it was matched, confidence, the other candidates, and whether it's verified.

  verified = yes   IDs from dry_run_results_usb.csv (you reviewed those), or confirmed in the app
  matched          confident search match -> still needs your tick in the app's Review tab
  review           low confidence / close runner-up / two folders on one release -> you pick
  none             nothing found -> enter an ID in the app, or leave it

Writes ONLY library.db. Your music files and dry_run_results_usb.csv are not touched.
"""
import argparse
import csv
import json
import os
import sys
from collections import defaultdict

import check
from common import PROTECTED_CSVS, find_release_folder, folder_name, load_config, nfc, release_id_from_row
import library_db as L


def fill_details(db, rel_id, discogs_id):
    """Fetch (or read from cache) the release + master and store the fields."""
    from discogs_client import describe_release
    d = describe_release(int(discogs_id))
    db.execute("""UPDATE releases SET discogs_id=?, master_id=?, d_artist=?, d_title=?, label=?, catalog=?,
                  year=?, year_source=?, styles=?, discogs_url=?, proposed_name=?, discogs_updated=?
                  WHERE id=?""",
               (d["id"], d["master_id"] or None, d["artist"], d["title"], d["label"], d["catalog"] or "",
                d["year"] or "", d["year_source"] or "", "; ".join(d["styles"]), d["uri"],
                folder_name(d["catalog"], d["artist"], d["title"], d["year"]), L.now(), rel_id))
    db.commit()
    return d


def ensure_releases(db, library):
    releases, lib_root = check.find_releases(library, check.load_config()["quarantine"])
    ids = {}
    for rel in releases:
        ids[rel] = L.upsert_release(db, rel, name=nfc(os.path.basename(rel)), library=lib_root, missing=0)
    db.commit()
    return ids


def import_csv(db, library, csv_path, rel_ids):
    protected = os.path.basename(csv_path) in PROTECTED_CSVS
    with open(csv_path, newline="", encoding="utf-8") as f:   # read only
        rows = list(csv.DictReader(f))
    print(f"Reading {len(rows)} row(s) from {csv_path} (read-only"
          f"{', your hand-reviewed IDs count as verified' if protected else ''})")
    by_nfc = {nfc(p): p for p in rel_ids}
    found = missing = skipped = 0
    for row in rows:
        folder = find_release_folder(library, row)
        if folder is None:
            missing += 1
            continue
        path = os.path.abspath(str(folder))
        path = by_nfc.get(nfc(path), path)
        rid = rel_ids.get(path) or L.upsert_release(db, path, name=nfc(folder.name), library=library)
        cur = db.execute("SELECT match_source, verified FROM releases WHERE id=?", (rid,)).fetchone()
        if cur["verified"] or cur["match_source"] == "manual":
            skipped += 1        # never overwrite something you've already confirmed
            continue
        did = release_id_from_row(row)
        if row.get("decision") == "auto" and did:
            db.execute("""UPDATE releases SET discogs_id=?, match_source=?, match_status='matched', verified=?,
                          confidence=?, match_notes=? WHERE id=?""",
                       (did, "usb_csv" if protected else "csv", 1 if protected else 0,
                        int(float(row.get("confidence") or 0)), row.get("notes") or "", rid))
        else:
            db.execute("""UPDATE releases SET match_source=?, match_status='none', match_notes=?
                          WHERE id=?""",
                       ("usb_csv" if protected else "csv",
                        ("left for review in the CSV: " + (row.get("notes") or "")).strip(), rid))
        found += 1
    db.commit()
    print(f"  {found} release folder(s) found and linked, {skipped} already confirmed (left alone), "
          f"{missing} CSV row(s) whose folder isn't in {library}")


def search_unmatched(db, rel_ids, limit=None):
    from dry_run import match_folder
    mcfg = load_config()["matching"]
    todo = [r for r in db.execute(
        "SELECT * FROM releases WHERE path IN (%s) AND discogs_id IS NULL AND match_source IS NULL"
        % ",".join("?" * len(rel_ids)), list(rel_ids))]
    if limit:
        todo = todo[:limit]
    print(f"\nSearching Discogs for {len(todo)} release(s) without an ID "
          f"(~{len(todo) * 6 // 60 + 1} min the first time, cached after)")
    for i, r in enumerate(todo, 1):
        try:
            row = match_folder(r["path"], mcfg)
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}/{len(todo)}] error  {r['name']}: {e}")
            continue
        did = row.get("release_id")
        status = "none" if not did else ("matched" if row["decision"] == "auto" else "review")
        db.execute("""UPDATE releases SET discogs_id=?, match_source='search', match_status=?, verified=0,
                      confidence=?, candidates=?, track_check=?, match_notes=? WHERE id=?""",
                   (did if status == "matched" else None, status, row.get("confidence") or 0,
                    row.get("candidates") or "[]", row.get("track_check") or "", row.get("notes") or "",
                    r["id"]))
        db.commit()
        if status == "matched":
            fill_details(db, r["id"], did)
        print(f"  [{i}/{len(todo)}] {status:7} {row.get('confidence') or 0:>3}  {r['name']}"
              + (f"\n           -> {row.get('proposed_new_name')}" if row.get("proposed_new_name") else ""))


def flag_shared_ids(db):
    """Two folders on one Discogs release -> both to review (unless you've verified them)."""
    by = defaultdict(list)
    for r in db.execute("SELECT id, name, discogs_id, verified FROM releases WHERE discogs_id IS NOT NULL AND missing=0"):
        by[r["discogs_id"]].append(r)
    n = 0
    for did, group in by.items():
        if len(group) < 2:
            continue
        names = [g["name"] for g in group]
        for g in group:
            if g["verified"]:
                continue
            others = " | ".join(x for x in names if x != g["name"])
            db.execute("UPDATE releases SET match_status='review', match_notes=? WHERE id=?",
                       (f"same Discogs release as: {others}", g["id"]))
            n += 1
    db.commit()
    return n


def main():
    ap = argparse.ArgumentParser(description="Store Discogs IDs + styles in library.db (renames nothing).")
    ap.add_argument("library", help="folder of release folders, e.g. \"/Volumes/MyUSB\"")
    ap.add_argument("--from-csv", help="import IDs from a dry-run CSV (read-only)")
    ap.add_argument("--search", action="store_true", help="search Discogs for releases still without an ID")
    ap.add_argument("--limit", type=int, help="only search this many (for a quick test)")
    args = ap.parse_args()

    library = os.path.abspath(os.path.expanduser(args.library))
    if not os.path.isdir(library):
        sys.exit(f"Not a folder: {library}")
    if args.from_csv and not os.path.exists(args.from_csv):
        sys.exit(f"CSV not found: {args.from_csv}")
    db = L.connect()
    rel_ids = ensure_releases(db, library)
    print(f"{len(rel_ids)} release folder(s) in {library}")

    if args.from_csv:
        import_csv(db, library, os.path.abspath(args.from_csv), rel_ids)

    # Styles, label, year etc. for every release that has an ID but no details yet
    need = [r for r in db.execute(
        "SELECT id, name, discogs_id FROM releases WHERE discogs_id IS NOT NULL AND discogs_updated IS NULL "
        "AND path IN (%s)" % ",".join("?" * len(rel_ids)), list(rel_ids))]
    if need:
        print(f"\nFetching styles/label/year for {len(need)} release(s) by ID "
              f"(~{len(need) * 2.2 / 60:.0f} min the first time, cached after)")
    for i, r in enumerate(need, 1):
        try:
            d = fill_details(db, r["id"], r["discogs_id"])
            print(f"  [{i}/{len(need)}] {r['name'][:60]}  ->  {'; '.join(d['styles']) or '(no styles)'}")
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}/{len(need)}] could not fetch {r['discogs_id']} for {r['name']}: {e}")

    if args.search:
        search_unmatched(db, rel_ids, args.limit)

    shared = flag_shared_ids(db)
    q = "SELECT match_status, verified, COUNT(*) n FROM releases WHERE path IN (%s) GROUP BY 1,2" % \
        ",".join("?" * len(rel_ids))
    counts = defaultdict(int)
    for r in db.execute(q, list(rel_ids)):
        key = "verified" if r["verified"] else (r["match_status"] or "not searched yet")
        counts[key] += r["n"]
    print("\nReleases: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    if shared:
        print(f"{shared} release(s) share a Discogs ID with another folder - sent to review.")
    print("Nothing was renamed. Verify the rest in the app's Discogs review tab.")


if __name__ == "__main__":
    main()
