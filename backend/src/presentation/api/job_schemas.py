"""Pydantic v2 discriminated-union job parameter schemas and SSRF/UNC guards."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from domain.use_cases import DEFAULT_TECHNO_TERMS

_BLOCKED_SSRF_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)
_BLOCKED_SSRF_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".localhost",
    ".internal",
    ".arpa",
)
_SCHEME_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_FILE_OR_BAD_URI_RE = re.compile(r"^(?:file|ftp|ftps|gopher|dict|ldap|ldaps|smb|sftp):", re.IGNORECASE)


class JobSchemaError(ValueError):
    """Raised when job parameters fail Pydantic v2 / security validation."""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_reserved
        and not ip.is_multicast
        and not ip.is_unspecified
    )


def _reject_unc_or_control(value: str, field_name: str) -> None:
    if "\x00" in value or "\r" in value or "\n" in value:
        raise ValueError(f"{field_name} contains invalid control characters")
    if value.startswith(("\\\\", "//")):
        raise ValueError(f"{field_name} must not be a Windows UNC or network share path")


def _parse_optional_year(raw: Any, field_name: str = "min_year") -> int | None:
    if raw is None or raw == "" or raw == 0:
        return None
    if isinstance(raw, str) and raw.isdigit():
        raw = int(raw)
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} must be an integer year")
    if not (1900 <= raw <= 2100):
        raise ValueError(f"{field_name} must be between 1900 and 2100")
    return raw


def _parse_optional_genres(raw: Any) -> tuple[str, ...] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        if len(parts) > 100:
            raise ValueError("allowed_genres exceeds maximum length (100)")
        return tuple(parts) if parts else None
    if isinstance(raw, (list, tuple)):
        parts = [str(p).strip() for p in raw if str(p).strip()]
        if len(parts) > 100:
            raise ValueError("allowed_genres exceeds maximum length (100)")
        return tuple(parts) if parts else None
    raise ValueError("allowed_genres must be a list of strings or comma-separated string")


def _parse_optional_int(
    raw: Any,
    field_name: str,
    *,
    minimum: int = 1,
    maximum: int | None = None,
) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} must be an integer")
    if raw < minimum:
        raise ValueError(f"{field_name} must be at least {minimum}")
    if maximum is not None and raw > maximum:
        raise ValueError(f"{field_name} must be at most {maximum}")
    return raw


def _parse_comma_or_verbatim_list(
    raw: Any,
    field_name: str,
    *,
    max_items: int = 500,
) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    elif isinstance(raw, (list, tuple)):
        items = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError(f"{field_name} must contain strings")
            cleaned = item.strip()
            if cleaned:
                # Preserve comma-containing list elements verbatim (e.g. "Earth, Wind & Fire").
                items.append(cleaned)
    else:
        raise ValueError(f"{field_name} must be a list of strings or comma-separated string")

    deduped = list(dict.fromkeys(items))
    if len(deduped) > max_items:
        raise ValueError(f"{field_name} must contain at most {max_items} items")
    return deduped


def _is_http_url(source: str) -> bool:
    return bool(_SCHEME_PREFIX_RE.match(source)) and source.lower().startswith(
        ("http://", "https://")
    )


def _validate_url_literal_ssrf(url: str) -> str:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}; only http/https allowed")
    if not parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must specify a valid host without embedded credentials")
    host = parsed.hostname
    if not host:
        raise ValueError("URL is missing hostname")
    host_lower = host.rstrip(".").lower()
    if host_lower in _BLOCKED_SSRF_HOSTS or host_lower.endswith(_BLOCKED_SSRF_SUFFIXES):
        raise ValueError(f"Blocked non-public host {host!r} in source URL")
    try:
        ip = ipaddress.ip_address(host_lower)
    except ValueError:
        if "." not in host_lower or not all(bool(lbl) for lbl in host_lower.split(".")):
            raise ValueError(f"Blocked unqualified host {host!r} in source URL") from None
        return host_lower

    if not _is_public_ip(ip):
        raise ValueError(f"Blocked private or non-public IP {host!r} in source URL")
    return host_lower


async def check_source_url_ssrf_async(
    source: str,
    dns_resolver: Callable[[str], Awaitable[Sequence[str]]] | None = None,
) -> None:
    """Resolve URL hostname asynchronously and reject non-public / private DNS targets."""
    if not _is_http_url(source):
        return
    host = _validate_url_literal_ssrf(source)
    try:
        ipaddress.ip_address(host)
        return  # Already validated as a literal public IP.
    except ValueError:
        pass

    try:
        if dns_resolver is not None:
            resolved_ips = list(await dns_resolver(host))
        else:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            resolved_ips = [str(info[4][0]).split("%", 1)[0] for info in infos if info[4]]
    except Exception as exc:
        raise JobSchemaError(f"Could not resolve source URL host {host!r}: {exc}") from exc

    if not resolved_ips:
        raise JobSchemaError(f"Source URL host {host!r} resolved to zero addresses")

    for raw_ip in resolved_ips:
        try:
            ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        except ValueError as exc:
            raise JobSchemaError(f"Invalid DNS address {raw_ip!r} for {host!r}") from exc
        if not _is_public_ip(ip):
            raise JobSchemaError(
                f"Blocked private or non-public IP {raw_ip} resolved for host {host!r}"
            )


class IndexJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["index"] = "index"
    limit: StrictInt = Field(default=500, ge=0, le=1_000_000_000)
    track_batch_size: int | None = None
    batch_size: int | None = None
    cpu_workers: int | None = None
    download_concurrency: int | None = None
    turbo: StrictBool = False
    reindex: StrictBool = False
    local_upgrade_only: StrictBool = False
    maest_backfill_only: StrictBool = False
    muq_backfill_only: StrictBool = False
    retry_failed: StrictBool = False
    min_year: int | None = None
    allowed_genres: tuple[str, ...] | None = None
    electronic_only: StrictBool = False
    allow_missing_genre: StrictBool = True
    artists: list[str] = Field(default_factory=list)
    track_ids: list[str] = Field(default_factory=list)
    liked_only: StrictBool = False
    prioritize_liked: StrictBool = False

    @field_validator("track_batch_size", mode="before")
    @classmethod
    def _v_track_batch(cls, v: Any) -> int | None:
        return _parse_optional_int(v, "track_batch_size", minimum=1, maximum=512)

    @field_validator("cpu_workers", mode="before")
    @classmethod
    def _v_cpu_workers(cls, v: Any) -> int | None:
        return _parse_optional_int(v, "cpu_workers", minimum=1, maximum=64)

    @field_validator("download_concurrency", mode="before")
    @classmethod
    def _v_dl_concurrency(cls, v: Any) -> int | None:
        return _parse_optional_int(v, "download_concurrency", minimum=1, maximum=128)

    @field_validator("batch_size", mode="before")
    @classmethod
    def _v_window_batch(cls, v: Any) -> int | None:
        """Accept positive integer GPU batch size; coerce '' and 'auto' to None."""
        if v is None or v == "":
            return None
        if isinstance(v, str):
            cleaned = v.strip().lower()
            if cleaned == "" or cleaned == "auto":
                return None
            raise ValueError("batch_size must be a positive integer or 'auto'")
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("batch_size must be a positive integer or 'auto'")
        if v < 1 or v > 1024:
            raise ValueError("batch_size must be between 1 and 1024")
        return v

    @field_validator("min_year", mode="before")
    @classmethod
    def _v_min_year(cls, v: Any) -> int | None:
        return _parse_optional_year(v, "min_year")

    @field_validator("allowed_genres", mode="before")
    @classmethod
    def _v_genres(cls, v: Any) -> tuple[str, ...] | None:
        return _parse_optional_genres(v)

    @field_validator("artists", mode="before")
    @classmethod
    def _v_artists(cls, v: Any) -> list[str]:
        return _parse_comma_or_verbatim_list(v, "artists", max_items=500)

    @field_validator("track_ids", mode="before")
    @classmethod
    def _v_track_ids(cls, v: Any) -> list[str]:
        return _parse_comma_or_verbatim_list(v, "track_ids", max_items=10_000)


class SeedCrawlJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["seed-crawl"] = "seed-crawl"
    electronic_limit: StrictInt = Field(default=1000, ge=0, le=50_000)
    general_limit: StrictInt = Field(default=300, ge=0, le=50_000)
    max_depth: int | None = None
    use_local_seeds: StrictBool = False
    use_liked_seeds: StrictBool = False

    @field_validator("max_depth", mode="before")
    @classmethod
    def _v_max_depth(cls, v: Any) -> int | None:
        return _parse_optional_int(v, "max_depth", minimum=0, maximum=5)


class SeedLlmJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["seed-llm"] = "seed-llm"
    genre: str = ""
    genres: list[str] = Field(default_factory=list)
    count: StrictInt = Field(default=100, ge=1, le=1000)

    @model_validator(mode="before")
    @classmethod
    def _v_genre(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw_genre = data.get("genre", "")
        if not isinstance(raw_genre, str) or not raw_genre.strip():
            raise ValueError("genre must be a non-empty string")
        genres = [part.strip() for part in raw_genre.split(",") if part.strip()]
        if not genres or len(genres) > 50:
            raise ValueError("genre must specify between 1 and 50 genres")
        return {**data, "genre": raw_genre.strip(), "genres": genres}


class SeedItunesJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["seed-itunes"] = "seed-itunes"
    terms: tuple[str, ...] = DEFAULT_TECHNO_TERMS
    tracks_per_term: StrictInt = Field(default=200, ge=1, le=200)
    expand_compilations: StrictBool = True
    save_tracks: StrictBool = True
    min_year: int | None = None
    electronic_only: StrictBool = True
    allowed_genres: tuple[str, ...] | None = None
    strict_review_broad_electronic: StrictBool = True

    @field_validator("terms", mode="before")
    @classmethod
    def _v_terms(cls, raw_terms: Any) -> tuple[str, ...]:
        if raw_terms is None:
            return DEFAULT_TECHNO_TERMS
        if isinstance(raw_terms, str):
            parts = [p.strip() for p in raw_terms.split(",") if p.strip()]
            if not parts:
                raise ValueError("terms must not be empty")
            if len(parts) > 200:
                raise ValueError("terms must contain at most 200 entries")
            return tuple(parts)
        if isinstance(raw_terms, (list, tuple)):
            if len(raw_terms) == 0:
                raise ValueError("terms must not be empty")
            if len(raw_terms) > 200:
                raise ValueError("terms must contain at most 200 entries")
            parts = []
            for item in raw_terms:
                if not isinstance(item, str) or not item.strip():
                    raise ValueError("terms must contain non-empty strings")
                parts.append(item.strip())
            return tuple(parts)
        raise ValueError("terms must be a list of strings or comma-separated string")

    @field_validator("min_year", mode="before")
    @classmethod
    def _v_min_year(cls, v: Any) -> int | None:
        return _parse_optional_year(v, "min_year")

    @field_validator("allowed_genres", mode="before")
    @classmethod
    def _v_genres(cls, v: Any) -> tuple[str, ...] | None:
        return _parse_optional_genres(v)


class FetchMetadataJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["fetch-metadata"] = "fetch-metadata"
    artists_limit: StrictInt = Field(default=50, ge=1, le=5000)
    tracks_per_artist: StrictInt = Field(default=200, ge=1, le=200)
    retry_failed: StrictBool = False
    retry_filtered: StrictBool = False
    min_year: int | None = None
    electronic_only: StrictBool = True
    allowed_genres: tuple[str, ...] | None = None
    trusted_seeds_only: StrictBool = True
    strict_review_broad_electronic: StrictBool = True
    seed_names: list[str] = Field(default_factory=list)
    auto_index: StrictBool = False

    @field_validator("min_year", mode="before")
    @classmethod
    def _v_min_year(cls, v: Any) -> int | None:
        return _parse_optional_year(v, "min_year")

    @field_validator("allowed_genres", mode="before")
    @classmethod
    def _v_genres(cls, v: Any) -> tuple[str, ...] | None:
        return _parse_optional_genres(v)

    @field_validator("seed_names", mode="before")
    @classmethod
    def _v_seed_names(cls, v: Any) -> list[str]:
        return _parse_comma_or_verbatim_list(v, "seed_names", max_items=500)


class FetchArtistJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["fetch-artist"] = "fetch-artist"
    artist: str = ""
    artists: list[str] = Field(default_factory=list)
    tracks_per_artist: StrictInt = Field(default=50, ge=1, le=200)
    auto_index: StrictBool = True
    discover_related: StrictBool = False
    related_limit: StrictInt = Field(default=10, ge=0, le=100)
    min_year: int | None = None
    electronic_only: StrictBool = True
    allowed_genres: tuple[str, ...] | None = None
    strict_review_broad_electronic: StrictBool = True

    @model_validator(mode="before")
    @classmethod
    def _v_artist_inputs(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw_list = data.get("artists")
        if isinstance(raw_list, (list, tuple)):
            artists: list[str] = []
            for item in raw_list:
                if not isinstance(item, str):
                    raise ValueError("artists must contain strings")
                cleaned = item.strip()
                if cleaned:
                    artists.append(cleaned)
            if not artists:
                raise ValueError("artists must not be empty")
            if len(artists) > 200:
                raise ValueError("artists must contain at most 200 entries")
            artist_display = artists[0] if len(artists) == 1 else ", ".join(artists)
        else:
            raw_single = data.get("artist")
            if not isinstance(raw_single, str) or not raw_single.strip():
                raise ValueError("artist must be a non-empty string")
            artist_display = raw_single.strip()
            artists = [artist_display]
        return {**data, "artist": artist_display, "artists": artists}

    @field_validator("min_year", mode="before")
    @classmethod
    def _v_min_year(cls, v: Any) -> int | None:
        return _parse_optional_year(v, "min_year")

    @field_validator("allowed_genres", mode="before")
    @classmethod
    def _v_genres(cls, v: Any) -> tuple[str, ...] | None:
        return _parse_optional_genres(v)


class AnalyzeSetJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["analyze-set"] = "analyze-set"
    source: str
    shazam: StrictBool = True
    shazam_probes: StrictInt = Field(default=3, ge=1, le=5)
    comments: StrictBool = True
    keep_audio: StrictBool = False
    cookies_file: None = None
    cookies_from_browser: None = None

    @field_validator("source", mode="before")
    @classmethod
    def _v_source(cls, raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("source must be a URL or a local audio file path")
        cleaned = raw.strip()
        if len(cleaned) > 2048:
            raise ValueError("source exceeds maximum length")
        _reject_unc_or_control(cleaned, "source")
        if _FILE_OR_BAD_URI_RE.match(cleaned):
            raise ValueError("Unsupported URI scheme in source; use http(s) URL or local path")
        if _SCHEME_PREFIX_RE.match(cleaned):
            _validate_url_literal_ssrf(cleaned)
        return cleaned

    @field_validator("cookies_file", mode="before")
    @classmethod
    def _v_cookies_file(cls, raw: Any) -> None:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        raise ValueError(
            "cookies_file cannot be set via the HTTP API; configure YTDLP_COOKIES_FILE in .env or use `dig analyze-set --cookies`"
        )

    @field_validator("cookies_from_browser", mode="before")
    @classmethod
    def _v_cookies_browser(cls, raw: Any) -> None:
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        raise ValueError(
            "cookies_from_browser cannot be set via the HTTP API; configure YTDLP_COOKIES_FROM_BROWSER in .env or use CLI"
        )


class ImportLocalJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["import-local"] = "import-local"
    folder_path: str
    recursive: StrictBool = True
    seed_artists: StrictBool = True
    batch_size: StrictInt = Field(default=16, ge=1, le=48)
    reindex: StrictBool = False

    @field_validator("folder_path", mode="before")
    @classmethod
    def _v_folder_path(cls, raw: Any) -> str:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("folder_path must be a non-empty string")
        cleaned = raw.strip()
        if len(cleaned) > 1024:
            raise ValueError("folder_path exceeds maximum length")
        _reject_unc_or_control(cleaned, "folder_path")
        if _SCHEME_PREFIX_RE.match(cleaned) or _FILE_OR_BAD_URI_RE.match(cleaned):
            raise ValueError("folder_path must be a local filesystem directory, not a URI")
        return cleaned


class DownloadTracksJobParams(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: Literal["download-tracks"] = "download-tracks"
    track_ids: list[str]
    skip_existing: StrictBool = True
    auto_reindex: StrictBool = True

    @field_validator("track_ids", mode="before")
    @classmethod
    def _v_track_ids(cls, raw_ids: Any) -> list[str]:
        if not isinstance(raw_ids, (list, tuple)) or len(raw_ids) == 0:
            raise ValueError("track_ids must be a non-empty list of track IDs")
        if len(raw_ids) > 2000:
            raise ValueError("track_ids must contain at most 2000 track IDs")
        track_ids: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            if not isinstance(item, str) or not item.strip():
                raise ValueError("track_ids must contain non-empty strings")
            cleaned = item.strip()
            if cleaned not in seen:
                seen.add(cleaned)
                track_ids.append(cleaned)
        return track_ids


JobParamsUnion = Annotated[
    IndexJobParams
    | SeedCrawlJobParams
    | SeedLlmJobParams
    | SeedItunesJobParams
    | FetchMetadataJobParams
    | FetchArtistJobParams
    | AnalyzeSetJobParams
    | ImportLocalJobParams
    | DownloadTracksJobParams,
    Field(discriminator="kind"),
]

_JOB_PARAMS_ADAPTER: TypeAdapter[Any] = TypeAdapter(JobParamsUnion)

_KNOWN_KINDS: frozenset[str] = frozenset(
    {
        "index",
        "seed-crawl",
        "seed-llm",
        "seed-itunes",
        "fetch-metadata",
        "fetch-artist",
        "analyze-set",
        "import-local",
        "download-tracks",
    }
)


def validate_job_params(kind: str, params: dict[str, Any]) -> dict[str, Any]:
    """Validate ``(kind, params)`` via Pydantic v2 discriminated union."""
    from .job_manager import JobParamError

    if not isinstance(params, dict):
        raise JobParamError("params must be an object")
    if kind not in _KNOWN_KINDS:
        raise JobParamError(f"unknown job kind {kind!r}")

    try:
        validated = _JOB_PARAMS_ADAPTER.validate_python({**params, "kind": kind})
    except ValidationError as exc:
        err = exc.errors()[0]
        loc = tuple(x for x in err.get("loc", ()) if x != kind and x != "kind")
        field = str(loc[0]) if loc else "params"
        err_type = err.get("type", "")
        msg = err.get("msg", "Invalid job parameter")
        if msg.startswith("Value error, "):
            msg = msg[len("Value error, ") :]
        elif err_type in {"int_type", "int_parsing"}:
            msg = f"{field} must be an integer"
        elif err_type in {"bool_type", "bool_parsing"}:
            msg = f"{field} must be a boolean"
        elif err_type == "greater_than_equal":
            bound = err.get("ctx", {}).get("ge")
            msg = f"{field} must be at least {bound}"
        elif err_type == "less_than_equal":
            bound = err.get("ctx", {}).get("le")
            msg = f"{field} must be at most {bound}"
        raise JobParamError(msg) from exc

    dumped = validated.model_dump()
    dumped.pop("kind", None)
    return dumped


__all__ = [
    "AnalyzeSetJobParams",
    "DownloadTracksJobParams",
    "FetchArtistJobParams",
    "FetchMetadataJobParams",
    "ImportLocalJobParams",
    "IndexJobParams",
    "JobParamsUnion",
    "JobSchemaError",
    "SeedCrawlJobParams",
    "SeedItunesJobParams",
    "SeedLlmJobParams",
    "check_source_url_ssrf_async",
    "validate_job_params",
]
