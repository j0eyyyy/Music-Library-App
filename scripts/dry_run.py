#!/usr/bin/env python3
"""
dry_run.py -- match each release folder on Discogs and write a CSV for review.

    python3 scripts/dry_run.py <library_path> --csv reports/<name>.csv

READ-ONLY: renames nothing, tags nothing. Only reads folders/tags and asks Discogs.

What it looks at for each folder (one folder = one release):
  - the folder name (parser.py: artist / title / year / catalog)
  - the existing tags in the audio files (album artist, album, year, catalog #)
  - how many audio files there are and how long each one is
It searches Discogs with the folder name and the tags, scores the best few
releases on name similarity (70%) plus track count and durations (30%), and
names the folder from the winner:  [CATALOG] Artist - Title [Year]
(year = the Discogs master's original year, falling back to the release year).

decision column:
  auto    confident, clear winner, no other folder matched the same release
  review  low confidence, a close runner-up with a different name, no match,
          or two folders matching the same release. Run review.py to decide these.

Resumable: folders already in the CSV are skipped. Discogs lookups are cached
(reports/discogs_cache.sqlite), so re-runs are fast.
"""
import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict

from audio_tags import guess_from_tags, list_audio_files, map_files_to_tracks, read_tags
from common import PROJECT_DIR, folder_name, load_config, nfc, refuse_protected
from discogs_client import describe_release, search_release
from matcher import combined_confidence, score_match, score_tracks
from parser import parse_folder_name

FIELDNAMES = [
    "original_folder", "proposed_new_name", "catalog_no", "artist", "title", "year",
    "year_source", "label", "styles", "discogs_release_url", "release_id", "master_id",
    "confidence", "decision", "track_check", "notes", "candidates",
]


def _split_discogs_title(title):
    """Search results give 'Artist - Title' in one string."""
    t = (title or "").replace("–", "-").replace("—", "-")
    if " - " in t:
        a, _, rest = t.partition(" - ")
        return a.strip(), rest.strip()
    return None, t.strip()


def _searches(guess_f, guess_t):
    """The (query, catno) pairs to try, folder name first, then tags."""
    out = []
    for g in (guess_f, guess_t):
        q = " ".join(p for p in (g.get("artist"), g.get("title")) if p and p != "Various")
        if not q and not g.get("catalog"):
            continue
        if g.get("catalog"):
            out.append((q or None, g["catalog"]))
        if q:
            out.append((q, None))
    seen, unique = set(), []
    for s in out:
        key = (s[0] or "").lower(), (s[1] or "").lower()
        if key not in seen:
            seen.add(key)
            unique.append(s)
    return unique[:4]


def release_fields(rel):
    """CSV columns that come straight from a described Discogs release."""
    return {
        "proposed_new_name": folder_name(rel["catalog"], rel["artist"], rel["title"], rel["year"]),
        "catalog_no": rel["catalog"] or "",
        "artist": rel["artist"], "title": rel["title"], "year": rel["year"] or "",
        "year_source": rel["year_source"] or "", "label": rel["label"],
        "styles": "; ".join(rel["styles"]),
        "discogs_release_url": rel["uri"], "release_id": rel["id"], "master_id": rel["master_id"],
    }


def _name_key(rel):
    """Releases that would give the same folder name (ignoring catalog spacing/case and year)."""
    squash = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())  # noqa: E731
    return squash(rel["catalog"]), squash(rel["artist"]), squash(rel["title"])


def match_folder(folder_path, mcfg):
    name = os.path.basename(folder_path)
    guess_f = parse_folder_name(name)
    files = list_audio_files(folder_path)
    tags = [read_tags(p) for p in files]
    guess_t = guess_from_tags(tags) if tags else {}
    lengths = [t["length"] for t in tags]

    results = {}
    errors = []
    for q, catno in _searches(guess_f, guess_t):
        try:
            for r in search_release(q, catno=catno, per_page=8).get("results", []):
                results.setdefault(r["id"], r)
        except Exception as exc:  # noqa: BLE001 -- keep going, report it
            errors.append(str(exc))

    # Name score for every search hit, then the top few get the full release (tracklist).
    scored = []
    for r in results.values():
        artist, title = _split_discogs_title(r.get("title"))
        cand = {"artist": artist, "title": title, "year": str(r.get("year") or ""),
                "catno": r.get("catno")}
        ns = max(score_match(guess_f, cand), score_match(guess_t, cand) if guess_t else 0)
        scored.append((ns, r["id"]))
    scored.sort(reverse=True)

    cands = []
    for ns, rid in scored[:3]:
        try:
            rel = describe_release(rid)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"release {rid}: {exc}")
            continue
        tp, reasons = score_tracks(lengths, [t["duration"] for t in rel["tracks"]])
        conf = combined_confidence(ns, tp)
        cands.append({"conf": conf, "rel": rel, "reasons": [f"name {ns}/100"] + reasons})
    # Ties (e.g. two pressings) go to the one whose catalog # is already on the folder/tags.
    have = {(g.get("catalog") or "").lower() for g in (guess_f, guess_t)} - {""}
    cands.sort(key=lambda c: (c["conf"], (c["rel"]["catalog"] or "").lower() in have), reverse=True)

    row = {"original_folder": nfc(name), "confidence": 0, "decision": "review"}
    if not cands:
        row["notes"] = "Discogs error: " + "; ".join(errors) if errors else "No Discogs results"
        row["proposed_new_name"] = ""
        return row

    best = cands[0]
    rel = best["rel"]
    pairs, how, problem = map_files_to_tracks(files, rel["tracks"], mcfg["track_duration_tolerance"])
    row.update(release_fields(rel))
    row.update({
        "confidence": best["conf"],
        "track_check": f"ok ({how})" if pairs else problem,
        "candidates": json.dumps([{
            "id": c["rel"]["id"], "confidence": c["conf"],
            "name": folder_name(c["rel"]["catalog"], c["rel"]["artist"], c["rel"]["title"], c["rel"]["year"]),
            "why": ", ".join(c["reasons"])} for c in cands[: mcfg["candidates_shown"]]], ensure_ascii=False),
    })

    notes = []
    if best["conf"] < mcfg["auto_threshold"]:
        notes.append(f"low confidence ({best['conf']})")
    if len(cands) > 1:
        r2 = cands[1]
        n1, n2 = _name_key(rel), _name_key(r2["rel"])
        if best["conf"] - r2["conf"] < mcfg["min_margin"] and n1 != n2:
            notes.append(f"close runner-up: {r2['rel']['catalog'] or 'no cat#'} "
                         f"{r2['rel']['artist']} - {r2['rel']['title']} ({r2['conf']})")
    if not files:
        notes.append("no audio files in folder")
    row["decision"] = "review" if notes else "auto"
    row["notes"] = "; ".join(notes)
    return row


def flag_duplicates(out_path):
    """Two folders matching the same release -> both go to review. Rewrites this run's CSV only."""
    with open(out_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    by_id = defaultdict(list)
    for r in rows:
        if r.get("release_id"):
            by_id[r["release_id"]].append(r)
    dupes = [g for g in by_id.values() if len(g) > 1]
    for group in dupes:
        names = [r["original_folder"] for r in group]
        for r in group:
            others = [n for n in names if n != r["original_folder"]]
            note = "same Discogs release as: " + " | ".join(others)
            if note not in r["notes"]:
                r["notes"] = "; ".join(x for x in (r["notes"], note) if x)
            r["decision"] = "review"
    tmp = out_path + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, out_path)
    return dupes


def main():
    ap = argparse.ArgumentParser(description="Read-only Discogs matching -> CSV for review.")
    ap.add_argument("library_path", help="Folder containing release subfolders")
    ap.add_argument("--csv", default=os.path.join(PROJECT_DIR, "reports", "dry_run_results.csv"),
                    help="Output CSV (default: reports/dry_run_results.csv)")
    args = ap.parse_args()

    if not os.path.isdir(args.library_path):
        sys.exit(f"Error: {args.library_path} is not a directory")
    out_path = os.path.abspath(args.csv)
    refuse_protected(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    mcfg = load_config()["matching"]

    subfolders = sorted(d for d in os.listdir(args.library_path)
                        if os.path.isdir(os.path.join(args.library_path, d)) and not d.startswith("."))

    done = set()
    if os.path.exists(out_path):
        with open(out_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            if "release_id" not in (reader.fieldnames or []):
                sys.exit(f"{out_path} was made by the old dry_run.py. Pass a new --csv path.")
            done = {r["original_folder"] for r in reader}
        if done:
            print(f"Resuming: {len(done)} folder(s) already in {out_path}")

    todo = [d for d in subfolders if nfc(d) not in done]
    with open(out_path, "a" if done else "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDNAMES)
        if not done:
            w.writeheader()
        for i, d in enumerate(todo, 1):
            row = match_folder(os.path.join(args.library_path, d), mcfg)
            w.writerow(row)
            f.flush()
            print(f"[{i}/{len(todo)}] {row['decision']:6} {row['confidence']:>3}  {d}"
                  + (f"\n          -> {row['proposed_new_name']}" if row.get("proposed_new_name") else "")
                  + (f"\n          !! {row['notes']}" if row.get("notes") else ""))

    dupes = flag_duplicates(out_path)
    with open(out_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    auto = sum(r["decision"] == "auto" for r in rows)
    print(f"\nWrote {out_path}: {auto} auto, {len(rows) - auto} review")
    if dupes:
        print(f"{len(dupes)} release(s) matched by more than one folder -- all sent to review.")
    print("Read-only run: nothing was renamed or tagged. Next: review.py for the 'review' rows.")


if __name__ == "__main__":
    main()
