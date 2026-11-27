"""
matcher.py

Scores how well a parsed folder-name "guess" matches a Discogs candidate
release. Returns an integer confidence 0-100.

Uses only Python's standard library (difflib.SequenceMatcher) for fuzzy
string similarity -- no rapidfuzz dependency, since pip install is not
guaranteed to be available everywhere this runs.

Scoring weights (sum to 100 when everything matches and no catalog number
was available to check; catalog match adds bonus points on top when
present, see below):
    - Artist similarity:   35 points max
    - Title similarity:    35 points max
    - Year match:          20 points max (exact), partial credit if off by
                            1-2 years, 0 if further off or missing
    - Catalog number match: 10 points max (only scored if the guess had a
                            catalog number to compare; otherwise these
                            points are simply not awarded, capping max
                            achievable score at 90 in that case)
"""

from difflib import SequenceMatcher


def _normalize(s):
    if not s:
        return ""
    s = s.lower()
    # Drop punctuation that tends to differ between folder names and Discogs
    # titles (apostrophes, periods, parentheses, extra whitespace, "the").
    for ch in [".", ",", "'", '"', "(", ")", "[", "]", "/", "⁄", "*"]:
        s = s.replace(ch, "")
    s = " ".join(s.split())
    return s


def _similarity(a, b):
    a_n, b_n = _normalize(a), _normalize(b)
    if not a_n or not b_n:
        return 0.0
    return SequenceMatcher(None, a_n, b_n).ratio()


def _year_score(guess_year, candidate_year, max_points=20):
    if not guess_year or not candidate_year:
        return 0
    try:
        gy, cy = int(guess_year), int(candidate_year)
    except (TypeError, ValueError):
        return 0
    diff = abs(gy - cy)
    if diff == 0:
        return max_points
    if diff <= 2:
        # Weaker positive for off-by-1-2 years (reissue / promo dating, etc.)
        return max_points * (1 - diff / 3.0)
    return 0


def _catalog_score(guess_catalog, candidate_catalog, max_points=10):
    if not guess_catalog or not candidate_catalog:
        return None  # signal "not applicable" -- caller decides how to cap
    g = guess_catalog.lower().replace(" ", "").replace("-", "")
    c = candidate_catalog.lower().replace(" ", "").replace("-", "")
    if g == c:
        return max_points
    # Partial credit for fuzzy catalog match (e.g. "DER1" vs "DER 1").
    ratio = SequenceMatcher(None, g, c).ratio()
    return max_points * ratio if ratio > 0.7 else 0


def score_match(guess, candidate):
    """
    Args:
        guess: dict with keys artist/title/year/catalog (from parser.parse_folder_name)
        candidate: dict with keys artist/title/year/catno -- normalize Discogs
                   search-result fields into this shape before calling, e.g.:
                       {
                           "artist": "Rhythm Invention",
                           "title": "Crunch",
                           "year": "1992",
                           "catno": "NUKE 2",
                       }
                   (Discogs search results often return "title" as
                   "Artist - Title" combined -- split that before calling,
                   or pass the combined string as candidate["title"] and
                   leave candidate["artist"] as None; this function will
                   still get partial credit via title similarity.)

    Returns:
        int: confidence score 0-100
    """
    artist_sim = _similarity(guess.get("artist"), candidate.get("artist"))
    title_sim = _similarity(guess.get("title"), candidate.get("title"))

    # If candidate has no separate artist field, try matching guess's
    # "artist - title" combined against candidate's combined title too,
    # so we don't unfairly zero-out artist similarity.
    if not candidate.get("artist") and candidate.get("title"):
        combined_guess = f"{guess.get('artist') or ''} {guess.get('title') or ''}".strip()
        combined_sim = _similarity(combined_guess, candidate.get("title"))
        title_sim = max(title_sim, combined_sim)
        artist_sim = max(artist_sim, combined_sim * 0.5)

    artist_points = 35 * artist_sim
    title_points = 35 * title_sim
    year_points = _year_score(guess.get("year"), candidate.get("year"))
    catalog_points = _catalog_score(guess.get("catalog"), candidate.get("catno"))

    total = artist_points + title_points + year_points
    if catalog_points is not None:
        total += catalog_points

    return max(0, min(100, round(total)))


def score_tracks(file_lengths, discogs_durations):
    """
    Extra evidence from the audio itself. Returns (points 0-30, reasons list).
      Track count: same as Discogs 15, off by one 5, else 0.
      Durations (compared as sorted lists, so file order doesn't matter):
        mean gap <=2s 15, <=5s 10, <=10s 5, worse 0.
        Discogs has no durations: 7 (neutral -- neither for nor against).
    """
    reasons = []
    n_files, n_tracks = len(file_lengths), len(discogs_durations)
    if n_files == n_tracks:
        pts = 15
        reasons.append(f"{n_files} tracks match")
    elif abs(n_files - n_tracks) == 1:
        pts = 5
        reasons.append(f"{n_files} files vs {n_tracks} tracks on Discogs")
    else:
        reasons.append(f"{n_files} files vs {n_tracks} tracks on Discogs")
        return 0, reasons

    known = [d for d in discogs_durations if d]
    if n_files != n_tracks or len(known) < n_tracks or not all(file_lengths):
        return pts + 7, reasons + ["durations not comparable"]
    gaps = [abs(a - b) for a, b in zip(sorted(file_lengths), sorted(known))]
    mean = sum(gaps) / len(gaps)
    if mean <= 2:
        pts += 15
    elif mean <= 5:
        pts += 10
    elif mean <= 10:
        pts += 5
    reasons.append(f"durations within {mean:.0f}s on average")
    return pts, reasons


def combined_confidence(name_score, track_points):
    """Name similarity counts for 70%, track count + durations for the other 30."""
    return max(0, min(100, round(0.7 * name_score + track_points)))


if __name__ == "__main__":
    guess = {"artist": "Rhythm Invention", "title": "Crunch", "year": "1992", "catalog": "NUKE 2"}
    candidate = {"artist": "Rhythm Invention", "title": "Crunch", "year": "1992", "catno": "NUKE 2"}
    print(score_match(guess, candidate))  # expect ~100
