"""
parser.py

Parses messy music-release folder names into a best-guess structured dict:
    {"artist": str|None, "title": str|None, "year": str|None, "catalog": str|None}

Folder names in the wild look like (real examples from a real library):
    "Quartz Featuring Lisa Jane - Distant [1992]"
    "R TO R 003 - Various - Back To Attack Vol. 1 - (1990) - (320 MP3)"
    "Radiotrance – The Russian (TRA032) (1997)"
    "Raymond Castoldi q- Biosphere [XR-1 - 1992]"
    "Rob Pearson & Robin Ball - Don't Put Up Wit Dat (Groove Pleasure - GPL 11) (2006)"
    "revenge.  [1990] slave [ep]"

Heuristics implemented:
    1. Strip known "format noise" tokens (320 MP3, FLAC, WAV, EP, E.P., etc.)
       before treating remaining bracket/paren content as a possible catalog
       number.
    2. Normalize all the separator variants seen in the wild ( -, – en dash,
       — em dash, ‎– (LRM + en dash), ⁄ fraction slash) to a
       plain " - ".
    3. Extract a 4-digit year (1900-2099) from anywhere in the name.
    4. Extract a catalog number: prefer an explicit token that looks like a
       label code (letters+digits, e.g. "NUKE 7", "XR-1", "DER 1", "TRA032",
       "FB0007") found inside brackets/parens, after removing the year and
       known noise tokens from that bracket's content.
    5. Whatever remains, split on the (normalized) " - " separator into
       artist / title, taking the leading leftover catalog-prefix (e.g. a
       stray "R TO R 003" before "Various") into account.
"""

import re

# Tokens that indicate file format / rip quality, NOT a catalog number.
_FORMAT_NOISE = re.compile(
    r"\b(320\s*MP3|MP3|FLAC(?:-?24)?|24-?BIT|24-?FLAC|ALAC|WAV|AIFF?|CDr|CD|"
    r"VINYL(?:\s*ONLY)?|E\.?P\.?|LP|"
    r"REISSUE|REMASTERED|PROMO|WHITE\s*LABEL)\b",
    re.IGNORECASE,
)

# All the separator variants seen in folder names, normalized to " - ".
_SEPARATORS = [
    "‎–",  # LRM + en dash (appears as "‎–" in some folders)
    "–",  # en dash
    "—",  # em dash
    "⁄",  # fraction slash (used as a "/" stand-in in some titles)
]

_YEAR_RE = re.compile(r"\b(19[0-9]{2}|20[0-9]{2})\b")

# A "catalog-looking" token: starts with letters (or a label-style prefix),
# contains at least one digit, fairly short. Examples: NUKE7, NUKE 7, XR-1,
# DER 1, TRA032, FB0007, GPL 11, R TO R 003, 12ROB42.
_CATALOG_RE = re.compile(
    r"\b([A-Za-z]{1,6}[\s\-]?(?:TO[\s\-]?[A-Za-z0-9]{1,6}[\s\-]?)?\d{1,4}[A-Za-z0-9\-]*)\b"
)


def _normalize_separators(name):
    out = name
    for sep in _SEPARATORS:
        out = out.replace(sep, "-")
    return out


def _strip_format_noise(text):
    return _FORMAT_NOISE.sub("", text).strip()


def _extract_bracketed(name):
    """Return list of contents found inside (...) or [...] groups, in order."""
    return re.findall(r"[\[\(]([^\[\]\(\)]*)[\]\)]", name)


def _looks_like_catalog(token):
    token = token.strip(" -")
    if not token:
        return False
    if _YEAR_RE.fullmatch(token):
        return False  # it's just a year, not a catalog number
    if not re.search(r"\d", token):
        return False  # catalog numbers virtually always contain a digit
    if len(token) > 20:
        return False
    return True


def parse_folder_name(name):
    """
    Parse a release folder name into {"artist", "title", "year", "catalog"}.
    Any field that can't be determined is None.
    """
    original = name.strip()
    working = _normalize_separators(original)

    # --- Year -------------------------------------------------------
    year_match = _YEAR_RE.search(working)
    year = year_match.group(1) if year_match else None

    # --- Catalog number ----------------------------------------------
    catalog = None
    bracket_contents = _extract_bracketed(working)
    for content in bracket_contents:
        cleaned = _strip_format_noise(content)
        # Remove the year from this bracket's content before testing.
        cleaned_no_year = _YEAR_RE.sub("", cleaned).strip(" -")
        if not cleaned_no_year:
            continue
        # If this bracket is exactly/only a year, skip (handled above).
        if _looks_like_catalog(cleaned_no_year):
            catalog = cleaned_no_year
            break
        # Bracket might contain "XR-1 - 1992" type combos already stripped
        # of year; also handle "Groove Pleasure - GPL 11" (label - catno).
        if " - " in cleaned_no_year:
            parts = [p.strip() for p in cleaned_no_year.split(" - ")]
            for p in reversed(parts):  # catno usually trails the label name
                if _looks_like_catalog(p):
                    catalog = p
                    break
            if catalog:
                break

    # Fallback: a leading "CATALOGNO - Various - Title..." pattern, e.g.
    # "R TO R 003 - Various - Back To Attack Vol. 1 - (1990) - (320 MP3)"
    if not catalog:
        leading_match = re.match(
            r"^([A-Za-z]+(?:\s+TO\s+[A-Za-z]+)?\s*\d{2,4})\s*-\s*", working, re.IGNORECASE
        )
        if leading_match and _looks_like_catalog(leading_match.group(1)):
            catalog = leading_match.group(1).strip()

    # --- Strip brackets/parens entirely now that we've harvested year/catalog
    core = re.sub(r"[\[\(][^\[\]\(\)]*[\]\)]", "", working).strip()

    # Remove a leading catalog-number prefix from the core text if present
    # (e.g. "R TO R 003 - Various - Back To Attack Vol. 1 -" -> "Various - ...")
    if catalog:
        core = re.sub(
            r"^\s*" + re.escape(catalog) + r"\s*-\s*", "", core, flags=re.IGNORECASE
        )

    core = _strip_format_noise(core)
    # Collapse stray trailing/leading separators and whitespace left behind.
    core = re.sub(r"\s*-\s*$", "", core).strip(" -")
    core = re.sub(r"\s{2,}", " ", core)

    # --- Artist / Title split -----------------------------------------
    artist = None
    title = None
    if " - " in core:
        artist_part, _, title_part = core.partition(" - ")
        artist = artist_part.strip() or None
        title = title_part.strip(" -") or None
    elif core:
        # No separator found -- treat the whole thing as the title with an
        # unknown artist (rare case, e.g. malformed names).
        title = core.strip() or None

    # Clean up common trailing junk in the title.
    if title:
        title = re.sub(r"\s*-\s*$", "", title).strip()

    # Normalize "VA" (a common shorthand for compilations) to "Various",
    # matching how Discogs itself names compilation-album artists.
    if artist and re.fullmatch(r"VA", artist, re.IGNORECASE):
        artist = "Various"

    return {
        "artist": artist,
        "title": title,
        "year": year,
        "catalog": catalog,
    }


if __name__ == "__main__":
    samples = [
        "Quartz Featuring Lisa Jane - Distant [1992]",
        "R TO R 003 - Various - Back To Attack Vol. 1 - (1990) - (320 MP3)",
        "RAC - Hula Hoops [1993]",
        "Radiotrance ‎– The Russian (TRA032) (1997)",
        "Raymond Castoldi q- Biosphere [XR-1 - 1992]",
        "Rob Pearson & Robin Ball - Don't Put Up Wit Dat (Groove Pleasure - GPL 11) (2006)",
        "Reset - Robodisco ⁄ Pickpocket [2001]",
        "revenge.  [1990] slave [ep]",
        "Relative Progress - Illustrated Primer E.P. (DER 1) (1996)",
    ]
    for s in samples:
        print(s, "->", parse_folder_name(s))
