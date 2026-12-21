"""Extract collaborator, featured, and remixer names from track metadata."""

from __future__ import annotations

import re

_FEAT_IN_ARTIST = re.compile(r"\b(?:featuring|feat|ft|with)\b\.?", flags=re.IGNORECASE)
_FEAT_IN_TITLE = re.compile(r"\b(?:featuring|feat|ft)\b\.?", flags=re.IGNORECASE)
_SEPARATOR = re.compile(
    r"\s*(?:,|;|×|\+|\||\s+x\s+)\s*",
    flags=re.IGNORECASE,
)
_AMP_SEPARATOR = re.compile(r"\s*&\s*")
_PARENS_SEGMENT = re.compile(r"\(([^()]*)\)")
_BRACKET_SEGMENT = re.compile(r"\[([^\[\]]*)\]")
_REMIX_INNER = re.compile(
    r"^(?P<name>.+?)\s+(?:remix|edit|bootleg|rework|vip|mix)\s*$",
    flags=re.IGNORECASE,
)
_REMIX_DASH = re.compile(
    r"\s[-–—]\s*(?P<name>[^-–—]+?)\s+"
    r"(?:remix|edit|bootleg|rework|vip|mix)\b",
    flags=re.IGNORECASE,
)
_TRAILING_ROLE = re.compile(
    r"\s+(?:remix|edit|bootleg|rework|vip|mix|version|remaster|remastered)$",
    flags=re.IGNORECASE,
)
_REMIX_TRAILING_ROLE = re.compile(
    r"(?:\s+(?:extended|original|radio|club|dub|vip|instrumental|acoustic))+\s*$",
    flags=re.IGNORECASE,
)
_GENERIC_NAMES = frozenset(
    {
        "acoustic",
        "club",
        "club mix",
        "dub",
        "edit",
        "extended",
        "extended mix",
        "instrumental",
        "live",
        "mixed",
        "original",
        "original mix",
        "radio",
        "radio edit",
        "remaster",
        "remastered",
        "remix",
        "rework",
        "single",
        "unknown",
        "various artists",
        "version",
        "vip",
    }
)


def _extract_remix_credits(raw: str) -> list[str]:
    """Strip trailing remix qualifiers before splitting multi-remixer credits."""
    cleaned = _REMIX_TRAILING_ROLE.sub("", raw).strip()
    if not cleaned:
        return []
    return [part for part in _SEPARATOR.split(cleaned) if part.strip()]


def _extract_bracketed_credits(title: str) -> tuple[list[str], str]:
    """Extract remix/featuring credits strictly inside balanced () or [] segments."""
    found: list[str] = []
    stripped = title

    for pattern in (_PARENS_SEGMENT, _BRACKET_SEGMENT):
        for match in pattern.finditer(stripped):
            inner = match.group(1).strip()
            if not inner:
                continue
            rm = _REMIX_INNER.match(inner)
            if rm:
                found.extend(_extract_remix_credits(rm.group("name")))
            elif _FEAT_IN_ARTIST.search(inner):
                tail = _FEAT_IN_ARTIST.split(inner, maxsplit=1)[-1]
                for part in _SEPARATOR.split(tail):
                    found.extend(_AMP_SEPARATOR.split(part))
        stripped = pattern.sub(" ", stripped)

    return found, stripped


def _has_unmatched_brackets(text: str) -> bool:
    stack: list[str] = []
    pairs = {"(": ")", "[": "]"}
    closing = {")": "(", "]": "["}
    for ch in text:
        if ch in pairs:
            stack.append(ch)
        elif ch in closing:
            if not stack or stack[-1] != closing[ch]:
                return True
            stack.pop()
    return bool(stack)


def parse_collaborators(artist_name: str, track_title: str = "") -> tuple[str, ...]:
    """Return distinct collaborator/remixer names in first-seen order."""
    if not isinstance(artist_name, str):
        raise TypeError("artist_name must be a string")
    if not isinstance(track_title, str):
        raise TypeError("track_title must be a string")

    candidates: list[str] = []
    bracket_credits, title_without_brackets = _extract_bracketed_credits(track_title)
    candidates.extend(bracket_credits)

    for match in _REMIX_DASH.finditer(title_without_brackets):
        candidates.extend(_extract_remix_credits(match.group("name")))

    # Only feat/ft/featuring outside brackets in title (never split "Dancing with Her")
    if _FEAT_IN_TITLE.search(title_without_brackets):
        featured = _FEAT_IN_TITLE.split(title_without_brackets, maxsplit=1)[-1]
        for part in _SEPARATOR.split(featured):
            candidates.extend(_AMP_SEPARATOR.split(part))

    normalized_artist = _FEAT_IN_ARTIST.sub("|", artist_name)
    for part in _SEPARATOR.split(normalized_artist):
        amp_parts = [p.strip() for p in _AMP_SEPARATOR.split(part) if p.strip()]
        if (
            len(amp_parts) == 2
            and len(amp_parts[0].split()) == 1
            and len(amp_parts[1].split()) == 1
            and amp_parts[0].casefold() != amp_parts[1].casefold()
        ):
            candidates.append(part)
        else:
            candidates.extend(amp_parts)

    names: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        name = _clean_name(candidate)
        if not name:
            continue
        key = name.casefold()
        if key in _GENERIC_NAMES or key in seen:
            continue
        seen.add(key)
        names.append(name)
    return tuple(names)


def _clean_name(value: str) -> str:
    cleaned = value.strip(" \t\r\n-–—,;:{}'\"")
    cleaned = _TRAILING_ROLE.sub("", cleaned).strip()
    if not cleaned:
        return ""
    if any(ch in cleaned for ch in "()[]") and _has_unmatched_brackets(cleaned):
        return ""
    if len(cleaned) < 2 or len(cleaned) > 80:
        return ""
    if not any(character.isalnum() for character in cleaned):
        return ""
    return cleaned
