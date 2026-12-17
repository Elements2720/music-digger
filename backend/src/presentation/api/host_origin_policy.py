"""Host and Origin security policy and pure-ASGI middleware for the local API server."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values
from fastapi.responses import ORJSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]

DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "localhost",
    "[::1]",
)
DEFAULT_VITE_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
)
UNSAFE_HTTP_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _validate_allowed_host(raw: str) -> str:
    host = raw.strip()
    if not host:
        raise ValueError("Allowed host entry must not be empty")
    if "*" in host:
        raise ValueError(f"Wildcard host {raw!r} is not allowed in LOCAL_API_ALLOWED_HOSTS")
    if (
        "://" in host
        or "/" in host
        or "?" in host
        or "#" in host
        or "@" in host
        or any(ch.isspace() for ch in host)
    ):
        raise ValueError(
            f"Invalid host {raw!r} in LOCAL_API_ALLOWED_HOSTS (schemes, paths, and credentials are forbidden)"
        )

    if host.startswith("[") or host.endswith("]"):
        if not (host.startswith("[") and host.endswith("]")):
            raise ValueError(
                f"Invalid bracketed IPv6 host {raw!r} in LOCAL_API_ALLOWED_HOSTS (ports are not allowed)"
            )
        inner = host[1:-1]
        try:
            ipv6 = ipaddress.IPv6Address(inner)
        except ipaddress.AddressValueError as exc:
            raise ValueError(f"Invalid IPv6 host {raw!r} in LOCAL_API_ALLOWED_HOSTS") from exc
        if ipv6.is_unspecified:
            raise ValueError(f"Unspecified wildcard IPv6 host {raw!r} is not allowed")
        return f"[{ipv6.compressed.lower()}]"

    if ":" in host:
        raise ValueError(
            f"Host {raw!r} in LOCAL_API_ALLOWED_HOSTS must not include a port (and IPv6 literals must be bracketed)"
        )

    try:
        ipv4 = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        lowered = host.rstrip(".").lower()
        labels = lowered.split(".")
        if not labels or not all(_DNS_LABEL_RE.match(lbl) for lbl in labels):
            raise ValueError(f"Invalid hostname {raw!r} in LOCAL_API_ALLOWED_HOSTS") from None
        return lowered

    if ipv4.is_unspecified:
        raise ValueError(f"Unspecified wildcard IPv4 host {raw!r} is not allowed")
    return str(ipv4)


def _validate_allowed_origin(raw: str) -> str:
    origin = raw.strip()
    if not origin or "*" in origin:
        raise ValueError(f"Invalid or wildcard origin {raw!r} in LOCAL_API_ALLOWED_ORIGINS")
    parsed = urlsplit(origin)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"Origin {raw!r} must use http:// or https:// with a host")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError(f"Origin {raw!r} must not contain path, query, fragment, or credentials")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


@dataclass(frozen=True, slots=True)
class LocalApiPolicy:
    """Allowlists enforced by local HTTP Host and Origin middleware."""

    allowed_hosts: tuple[str, ...]
    allowed_origins: frozenset[str]


class OriginEnforcementMiddleware:
    """Pure-ASGI middleware rejecting cross-origin unsafe HTTP methods with 403."""

    def __init__(self, app: ASGIApp, *, allowed_origins: frozenset[str]) -> None:
        self.app = app
        self.allowed_origins = frozenset(allowed_origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope.get("method", "").upper() in UNSAFE_HTTP_METHODS
        ):
            origin: str | None = None
            for raw_key, raw_val in scope.get("headers", ()):
                if raw_key.lower() == b"origin":
                    origin = raw_val.decode("latin-1")
                    break
            if origin is not None and origin not in self.allowed_origins:
                response = ORJSONResponse(
                    status_code=403,
                    content={"detail": "Origin not allowed"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def resolve_local_api_policy(
    env: Mapping[str, str] | None = None,
    *,
    serve_port: int | None = None,
    repo_root: Path | None = None,
) -> LocalApiPolicy:
    """Resolve local Host and Origin allowlists from defaults, `.env`, and process env."""
    if env is None:
        root = repo_root or REPOSITORY_ROOT
        env_path = root / ".env"
        merged: dict[str, str] = {}
        if env_path.is_file():
            for key, value in dotenv_values(env_path).items():
                if value is not None and str(value).strip():
                    merged[key] = str(value)
        for key, value in os.environ.items():
            if value.strip():
                merged[key] = value
        source: Mapping[str, str] = merged
    else:
        source = env

    extra_hosts = tuple(
        _validate_allowed_host(item)
        for item in _parse_csv(source.get("LOCAL_API_ALLOWED_HOSTS"))
    )
    hosts = tuple(
        dict.fromkeys(
            (
                *DEFAULT_ALLOWED_HOSTS,
                *extra_hosts,
            )
        )
    )

    serve_origins: tuple[str, ...] = (
        (
            f"http://127.0.0.1:{serve_port}",
            f"http://localhost:{serve_port}",
            f"http://[::1]:{serve_port}",
        )
        if serve_port is not None
        else ()
    )
    extra_origins = tuple(
        _validate_allowed_origin(item)
        for item in _parse_csv(source.get("LOCAL_API_ALLOWED_ORIGINS"))
    )
    origins = frozenset(
        (
            *DEFAULT_VITE_ORIGINS,
            *serve_origins,
            *extra_origins,
        )
    )
    return LocalApiPolicy(allowed_hosts=hosts, allowed_origins=origins)


__all__ = [
    "DEFAULT_ALLOWED_HOSTS",
    "DEFAULT_VITE_ORIGINS",
    "UNSAFE_HTTP_METHODS",
    "LocalApiPolicy",
    "OriginEnforcementMiddleware",
    "resolve_local_api_policy",
]
