"""Curated Techno & underground electronic subgenre presets and pure guard filters."""

from __future__ import annotations

import functools
import re
import unicodedata
from collections.abc import Iterable, Sequence
from types import MappingProxyType
from typing import Literal

from ._validation import fold_ligatures, normalize_artist_key

TECHNO_SUBGENRE_PRESETS: tuple[str, ...] = (
    "Techno",
    "Underground Techno",
    "Melodic Techno",
    "Hard Techno",
    "Peak Time Techno",
    "Driving Techno",
    "Hypnotic Techno",
    "Raw Techno",
    "Industrial Techno",
    "Minimal Techno",
    "Acid Techno",
    "Dark Techno",
    "Deep Techno",
    "Hardcore Techno",
    "Schranz",
    "Melodic House",
    "Afro House",
    "Tech House",
    "Progressive House",
    "Deep House",
    "Acid House",
    "Trance",
    "Psytrance",
    "Electronic",
    "House",
    "Dance",
)

BROAD_ELECTRONIC_ONLY_TOKENS: frozenset[str] = frozenset({"dance", "electronic"})

ELECTRONIC_ALLOWED_GENRE_TOKENS: frozenset[str] = frozenset(
    {
        "techno",
        "electronic",
        "dance",
        "house",
        "trance",
        "electronica",
        "minimal",
        "hardcore",
        "hardstyle",
        "acid",
        "afro house",
        "melodic",
        "tech house",
        "deep house",
        "progressive",
        "psytrance",
        "schranz",
        "industrial",
        "rave",
        "club",
        "edm",
        "breakbeat",
        "drum & bass",
        "drum'n'bass",
        "dnb",
        "jungle",
        "dubstep",
        "uk garage",
        "electro",
        "idm",
        "ebm",
        "synthwave",
        "indie dance",
    }
)

NON_ELECTRONIC_BLOCKED_GENRE_TOKENS: frozenset[str] = frozenset(
    {
        "pop",
        "hip-hop",
        "hip hop",
        "rap",
        "r&b",
        "soul",
        "rock",
        "alternative",
        "country",
        "jazz",
        "classical",
        "ambient",
        "downtempo",
        "new age",
        "chillout",
        "meditation",
        "latin",
        "reggae",
        "metal",
        "folk",
        "blues",
        "punk",
        "indie",
        "soundtrack",
        "spoken word",
        "comedy",
        "children",
        "christian",
        "gospel",
        "k-pop",
        "j-pop",
        "disco",
        "funk",
        "singer/songwriter",
        "dancehall",
        "ccm",
        "bollywood",
        "britpop",
        "holiday",
        "minimalism",
        "karaoke",
        "vocal jazz",
        "pop punk",
        "pop latino",
        "worldwide",
        "worship",
        "lullaby",
    }
)

# Specific club/electronic cores that can override co-tagged non-electronic descriptors;
# intentionally excludes broad "dance"/"electronic" and excludes "ambient"/"downtempo".
_CORE_ELECTRONIC_TERMS: tuple[str, ...] = (
    "techno",
    "minimal techno",
    "melodic techno",
    "hard techno",
    "acid techno",
    "deep house",
    "tech house",
    "afro house",
    "progressive house",
    "house",
    "trance",
    "drum & bass",
    "dnb",
    "electronica",
    "breakbeat",
    "electro",
    "idm",
    "dubstep",
    "uk garage",
    "synthwave",
    "industrial",
    "ebm",
    "hardstyle",
    "psytrance",
    "schranz",
    "indie dance",
)

SOURCE_TRUST_RANK: MappingProxyType[str, int] = MappingProxyType(
    {
        "user": 100,
        "liked-artist": 90,
        "local-library": 85,
        "dj-set": 80,
        "user-approved-review": 70,
        "liked-related": 60,
        "deezer-graph": 55,
        "deezer": 55,
        "llm": 50,
        "itunes-crawl": 45,
        "itunes-snowball": 20,
        "unknown": 0,
    }
)

TRUSTED_SEED_SOURCES: frozenset[str] = frozenset(
    {
        "user",
        "liked-artist",
        "liked-related",
        "local-library",
        "llm",
        "deezer",
        "deezer-graph",
        "dj-set",
        "user-approved-review",
        "itunes-crawl",
    }
)

UNTRUSTED_DISCOVERY_SOURCES: frozenset[str] = frozenset(
    {
        "itunes-snowball",
        "unknown",
    }
)

NON_CLUB_ARTIST_KEYWORDS: tuple[str, ...] = (
    "karaoke",
    "lullaby",
    "nursery",
    "tribute",
    "cover band",
    "yoga",
    "sleep",
    "meditation",
    "lo-fi",
    "lofi",
    "study beats",
    "soundtrack",
    "orchestra",
    "choir",
    "workout",
    "kids",
)

NON_CLUB_TITLE_KEYWORDS: tuple[str, ...] = (
    "slowed",
    "sped up",
    "nightcore",
    "8d audio",
    "karaoke",
    "lullaby",
)

NamePatternPreset = Literal[
    "none", "corrupted", "non_club_keywords", "slowed_slop", "all_junk"
]
FetchDisposition = Literal["accept", "review", "reject"]

_GENRE_SPLIT_RE = re.compile(r"[,;/|]+")
_COLLAB_SPLIT_RE = re.compile(
    r"\s*(?:,|&|;|×|\+|\||\b(?:featuring|feat|ft|with|vs)\b\.?|\s+x\s+)\s*",
    flags=re.IGNORECASE,
)
_REMIX_CREDIT_RE = re.compile(
    r"[\(\[]\s*(?P<name>[^\)\]]+?)\s+"
    r"(?:remix|edit|bootleg|rework|vip|mix|version)\s*[\)\]]",
    flags=re.IGNORECASE,
)
_REMIX_DASH_RE = re.compile(
    r"\s[-–—]\s*(?P<name>[^-–—]+?)\s+"
    r"(?:remix|edit|bootleg|rework|vip|mix)\b",
    flags=re.IGNORECASE,
)
_FEAT_TAIL_RE = re.compile(
    r"\b(?:featuring|feat|ft)\b\.?\s+(?P<rest>.+?)(?:[\(\[]|$)",
    flags=re.IGNORECASE,
)


def _compile_token_alternation(tokens: Iterable[str]) -> re.Pattern[str]:
    ordered = sorted((tok for tok in tokens if tok), key=len, reverse=True)
    joined = "|".join(re.escape(tok) for tok in ordered)
    return re.compile(rf"(?<![a-z0-9])(?:{joined})(?![a-z0-9])")


@functools.lru_cache(maxsize=256)
def _compile_target_pattern(target: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(target)}(?![a-z0-9])")


_BLOCKED_GENRE_RE = _compile_token_alternation(NON_ELECTRONIC_BLOCKED_GENRE_TOKENS)
_ELECTRONIC_GENRE_RE = _compile_token_alternation(ELECTRONIC_ALLOWED_GENRE_TOKENS)
_CORE_ELECTRONIC_RE = _compile_token_alternation(_CORE_ELECTRONIC_TERMS)
_NON_CLUB_ARTIST_RE = _compile_token_alternation(NON_CLUB_ARTIST_KEYWORDS)


def seed_source_rank(source: str | None) -> int:
    """Return numeric trust rank for a seed source; unknown/blank returns 0."""
    if not source or not isinstance(source, str):
        return 0
    return SOURCE_TRUST_RANK.get(source.strip().casefold(), 0)


def is_trusted_seed_source(source: str | None) -> bool:
    """Return True only for explicitly trusted seed origins; unknown fails closed."""
    if not source or not isinstance(source, str):
        return False
    return source.strip().casefold() in TRUSTED_SEED_SOURCES


def _normalize_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", fold_ligatures(value))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.strip().casefold().split())


def _genre_segments(genre: str) -> tuple[str, ...]:
    parts = [p.strip().casefold() for p in _GENRE_SPLIT_RE.split(genre) if p.strip()]
    return tuple(parts) if parts else (genre.strip().casefold(),)


def is_broad_electronic_only(genre: str | None) -> bool:
    """Return True when ``genre`` carries only broad Dance/Electronic catch-all tags."""
    if not genre or not genre.strip():
        return False
    segments = _genre_segments(genre)
    return all(seg in BROAD_ELECTRONIC_ONLY_TOKENS for seg in segments)


def _has_blocked_genre_token(genre_low: str) -> bool:
    return bool(_BLOCKED_GENRE_RE.search(genre_low))


def _has_electronic_token(genre_low: str) -> bool:
    return bool(_ELECTRONIC_GENRE_RE.search(genre_low))


def _has_core_electronic_override(genre_low: str) -> bool:
    return bool(_CORE_ELECTRONIC_RE.search(genre_low))


def genre_matches_token_or_family(
    genre: str | None,
    targets: Sequence[str],
    *,
    exact_only: bool = False,
) -> bool:
    """Match ``genre`` against ``targets`` using consistent family rules across Fetch & Cleanup."""
    if not targets:
        return True
    if not genre or not genre.strip():
        return False
    segments = _genre_segments(genre)
    genre_low = " ".join(genre.strip().casefold().split())

    clean_targets = [
        " ".join(req.strip().casefold().split())
        for req in targets
        if req and req.strip()
    ]
    if not clean_targets:
        return True

    for target in clean_targets:
        if exact_only:
            if genre_low == target or any(seg == target for seg in segments):
                return True
            continue
        if _compile_target_pattern(target).search(genre_low):
            return True
    return False


def track_matches_genre_guard(
    genre: str | None,
    *,
    allowed_genres: Sequence[str] = (),
    electronic_only: bool = False,
) -> bool:
    """Return True when ``genre`` satisfies allowed list or electronic constraints."""
    if allowed_genres:
        return genre_matches_token_or_family(genre, allowed_genres)

    if electronic_only:
        if not genre or not genre.strip():
            # Preserve untagged local rips when calling legacy guard directly
            return True
        g_low = " ".join(genre.strip().casefold().split())
        has_electronic = _has_electronic_token(g_low)
        has_blocked = _has_blocked_genre_token(g_low)
        if has_electronic and not has_blocked:
            return True
        if has_blocked and not _has_core_electronic_override(g_low):
            return False
        return has_electronic

    return True


def track_matches_year(
    release_year: int | None,
    *,
    min_year: int | None = None,
    max_year: int | None = None,
    reject_none_on_filter: bool = False,
) -> bool:
    """Return True if ``release_year`` is within ``[min_year, max_year]``."""
    if min_year is not None:
        if release_year is None:
            return not reject_none_on_filter
        if release_year < min_year:
            return False

    if max_year is not None:
        if release_year is None:
            return not reject_none_on_filter
        if release_year > max_year:
            return False

    return True


def artist_matches_query(
    track_artist: str,
    track_title: str,
    query_artist: str,
) -> bool:
    """Return True when ``query_artist`` matches the track artist, group intact, or remix/feat."""
    norm_query = normalize_artist_key(query_artist)
    if not norm_query:
        return True

    norm_artist = normalize_artist_key(track_artist)
    if norm_artist == norm_query:
        return True

    # Check split artist tokens (collaborations / commas) AFTER exact whole-group check
    for part in _COLLAB_SPLIT_RE.split(track_artist):
        if normalize_artist_key(part) == norm_query:
            return True

    # Check remix / edit / feature credits in track title
    for match in _REMIX_CREDIT_RE.finditer(track_title):
        remixer = match.group("name")
        if normalize_artist_key(remixer) == norm_query:
            return True
        for part in _COLLAB_SPLIT_RE.split(remixer):
            if normalize_artist_key(part) == norm_query:
                return True

    for match in _REMIX_DASH_RE.finditer(track_title):
        remixer = match.group("name")
        if normalize_artist_key(remixer) == norm_query:
            return True

    feat_match = _FEAT_TAIL_RE.search(track_title)
    if feat_match:
        for part in _COLLAB_SPLIT_RE.split(feat_match.group("rest")):
            if normalize_artist_key(part) == norm_query:
                return True

    return False


def is_corrupted_artist_name(name: str) -> bool:
    """Return True if an artist name contains unmatched brackets or malformed split fragments."""
    if not name or not name.strip():
        return True
    pairs = {"(": ")", "[": "]"}
    closing = {")": "(", "]": "["}
    stack: list[str] = []
    for ch in name:
        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            if not stack or stack[-1] != closing[ch]:
                return True
            stack.pop()
    if stack:
        return True
    return not any(ch.isalnum() for ch in name)


def artist_matches_name_pattern(
    artist: str,
    titles: Sequence[str],
    preset: NamePatternPreset,
) -> bool:
    """Return True when artist or sample track titles match a non-club junk pattern preset."""
    if preset == "none":
        return False
    corrupted = is_corrupted_artist_name(artist)
    if preset == "corrupted":
        return corrupted
    artist_low = _normalize_text(artist)
    non_club = bool(_NON_CLUB_ARTIST_RE.search(artist_low))
    if preset == "non_club_keywords":
        return non_club
    titles_low = " | ".join(_normalize_text(t) for t in titles if t)
    slowed_slop = any(kw in titles_low for kw in NON_CLUB_TITLE_KEYWORDS)
    if preset == "slowed_slop":
        return slowed_slop
    if preset == "all_junk":
        return corrupted or non_club or slowed_slop
    return False


def classify_fetched_track(
    track_artist: str,
    track_title: str,
    genre: str | None,
    release_year: int | None,
    *,
    query_artist: str | None = None,
    trusted_artist: bool = False,
    min_year: int | None = None,
    electronic_only: bool = False,
    allowed_genres: Sequence[str] = (),
    strict_review_broad_electronic: bool = True,
    exact_genre_match: bool = False,
    reject_none_year: bool = False,
) -> tuple[FetchDisposition, str]:
    """Single shared fetch disposition precedence table across Library, Pipeline, and Crawl."""
    # Step 1: Artist identity check (artist queries only)
    if query_artist is not None and not artist_matches_query(
        track_artist, track_title, query_artist
    ):
        return ("reject", "artist_mismatch")

    clean_allowed = tuple(g.strip() for g in allowed_genres if g and g.strip())
    clean_genre = " ".join(genre.strip().split()) if genre and genre.strip() else None
    g_low = clean_genre.casefold() if clean_genre else ""

    # Step 2: Explicit blocked non-electronic genre check
    if electronic_only and clean_genre is not None:
        explicitly_allowed = bool(clean_allowed) and genre_matches_token_or_family(
            clean_genre, clean_allowed, exact_only=exact_genre_match
        )
        if not explicitly_allowed:
            has_blocked = _has_blocked_genre_token(g_low)
            if has_blocked and not _has_core_electronic_override(g_low):
                return ("reject", "blocked_genre")

    # Step 3: Known release year before min_year
    if min_year is not None and release_year is not None and release_year < min_year:
        return ("reject", "year_before_min")

    # Step 4: Known specific off-allowlist genre
    if (
        clean_allowed
        and clean_genre is not None
        and not is_broad_electronic_only(clean_genre)
        and not genre_matches_token_or_family(
            clean_genre, clean_allowed, exact_only=exact_genre_match
        )
    ):
        return ("reject", "off_allowlist_genre")

    # Step 5: Uncertain evidence / broad-only catch-all tag from untrusted artists -> review
    if not trusted_artist and strict_review_broad_electronic:
        if min_year is not None and release_year is None:
            return ("review", "missing_year_untrusted")
        if (electronic_only or clean_allowed) and clean_genre is None:
            return ("review", "missing_genre_untrusted")
        if (electronic_only or clean_allowed) and is_broad_electronic_only(clean_genre):
            return ("review", "broad_electronic_untrusted")

    # Step 6: Trusted artists & explicit opt-out modes
    if reject_none_year and min_year is not None and release_year is None:
        return ("reject", "missing_year")

    if clean_allowed:
        if genre_matches_token_or_family(
            clean_genre, clean_allowed, exact_only=exact_genre_match
        ):
            return ("accept", "accepted")
        if strict_review_broad_electronic and (
            clean_genre is None or is_broad_electronic_only(clean_genre)
        ):
            return ("review", "broad_electronic_allowlist")
        if not strict_review_broad_electronic and is_broad_electronic_only(clean_genre):
            return ("accept", "accepted")
        return ("reject", "off_allowlist_genre")

    if (
        electronic_only
        and clean_genre is not None
        and not _has_electronic_token(g_low)
    ):
        return ("reject", "non_electronic_genre")

    return ("accept", "accepted")


def track_passes_backlog_gate(
    genre: str | None,
    release_year: int | None,
    *,
    min_year: int | None = None,
    allowed_genres: Sequence[str] = (),
    electronic_only: bool = False,
    allow_missing_genre: bool = True,
) -> bool:
    """Optional backlog gate shared by IndexCatalog and Colab upload export."""
    if not track_matches_year(release_year, min_year=min_year):
        return False
    clean_genre = genre.strip() if genre and genre.strip() else None
    if clean_genre is None:
        return allow_missing_genre and not allowed_genres
    return track_matches_genre_guard(
        clean_genre,
        allowed_genres=allowed_genres,
        electronic_only=electronic_only,
    )
