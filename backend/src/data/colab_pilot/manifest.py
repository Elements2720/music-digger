"""Frozen JSONL manifest handling and public HTTPS preview URL validation."""

from __future__ import annotations

import hashlib
import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import orjson
from pydantic import BaseModel, ConfigDict, StrictStr, ValidationError

MANIFEST_KEYS: frozenset[str] = frozenset({"track_id", "preview_url"})

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)
_BLOCKED_SUFFIXES: tuple[str, ...] = (".local", ".localhost", ".internal", ".arpa")


@dataclass(frozen=True, slots=True)
class ManifestRow:
    """One track entry authorized for remote preview indexing."""

    track_id: str
    preview_url: str


def is_public_https_preview_url(url: str) -> bool:
    """Return True iff ``url`` is an HTTPS URL pointing to a public host without credentials."""
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped or stripped != url:
        return False
    try:
        parsed = urlsplit(stripped)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        return False
    host = parsed.hostname
    if not host:
        return False
    host_lower = host.rstrip(".").lower()
    if host_lower in _BLOCKED_HOSTNAMES or host_lower.endswith(_BLOCKED_SUFFIXES):
        return False
    try:
        ip = ipaddress.ip_address(host_lower)
    except ValueError:
        # Hostname must look like a qualified public domain name.
        if "." not in host_lower:
            return False
        return all(bool(label) for label in host_lower.split("."))
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def compute_bytes_sha256(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def compute_manifest_sha256(manifest_path: Path) -> str:
    """Return lowercase hex SHA-256 digest of ``manifest_path`` bytes."""
    return compute_bytes_sha256(manifest_path.read_bytes())


class _ManifestLineModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    track_id: StrictStr
    preview_url: StrictStr


def write_manifest(rows: Sequence[ManifestRow], output_path: Path) -> str:
    """Write ``rows`` as LF-delimited JSONL containing only ``track_id`` and ``preview_url``."""
    seen: set[str] = set()
    lines: list[bytes] = []
    for row in rows:
        if not row.track_id or not row.track_id.strip():
            raise ValueError("Manifest row has empty track_id")
        if row.track_id in seen:
            raise ValueError(f"Duplicate track_id in manifest: {row.track_id!r}")
        if not is_public_https_preview_url(row.preview_url):
            raise ValueError(
                f"Manifest row {row.track_id!r} has non-public or non-HTTPS preview_url"
            )
        seen.add(row.track_id)
        lines.append(
            orjson.dumps({"track_id": row.track_id, "preview_url": row.preview_url})
        )
    payload = (b"\n".join(lines) + (b"\n" if lines else b""))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(payload)
    return compute_bytes_sha256(payload)


def read_manifest_bytes(
    raw_bytes: bytes, *, source_name: str = "manifest"
) -> tuple[tuple[ManifestRow, ...], str]:
    """Strictly validate and digest raw frozen JSONL manifest bytes."""
    digest = compute_bytes_sha256(raw_bytes)
    try:
        raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Manifest is not valid UTF-8: {source_name}") from exc

    rows: list[ManifestRow] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(raw_bytes.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            raise ValueError(f"Manifest line {line_no} is empty")
        try:
            obj = orjson.loads(line)
        except orjson.JSONDecodeError as exc:
            raise ValueError(f"Manifest line {line_no} is invalid JSON: {exc}") from exc
        if not isinstance(obj, dict) or set(obj.keys()) != MANIFEST_KEYS:
            raise ValueError(
                f"Manifest line {line_no} must contain exact keys {sorted(MANIFEST_KEYS)}"
            )
        try:
            parsed = _ManifestLineModel.model_validate(obj)
        except ValidationError as exc:
            raise ValueError(f"Manifest line {line_no} is invalid: {exc}") from exc
        track_id = parsed.track_id
        preview_url = parsed.preview_url
        if not track_id.strip():
            raise ValueError(f"Manifest line {line_no} has invalid track_id")
        if track_id in seen_ids:
            raise ValueError(f"Duplicate track_id {track_id!r} on line {line_no}")
        if not is_public_https_preview_url(preview_url):
            raise ValueError(
                f"Manifest line {line_no} ({track_id!r}) has invalid or non-public HTTPS preview_url"
            )
        seen_ids.add(track_id)
        rows.append(ManifestRow(track_id=track_id, preview_url=preview_url))

    if not rows:
        raise ValueError(f"Manifest contains zero rows: {source_name}")
    return tuple(rows), digest


def read_manifest(manifest_path: Path) -> tuple[tuple[ManifestRow, ...], str]:
    """Read, strictly validate, and digest a frozen JSONL manifest file."""
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Manifest file not found: {manifest_path}")
    return read_manifest_bytes(manifest_path.read_bytes(), source_name=str(manifest_path))


__all__ = [
    "MANIFEST_KEYS",
    "ManifestRow",
    "compute_bytes_sha256",
    "compute_manifest_sha256",
    "is_public_https_preview_url",
    "read_manifest",
    "read_manifest_bytes",
    "write_manifest",
]
