"""Host and Origin security policy for the local API server."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

REPOSITORY_ROOT = Path(__file__).resolve().parents[4]

DEFAULT_ALLOWED_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "localhost",
    "[::1]",
    "testserver",
)
DEFAULT_VITE_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1:5173",
    "http://localhost:5173",
)
UNSAFE_HTTP_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True, slots=True)
class LocalApiPolicy:
    """Allowlists enforced by local HTTP Host and Origin middleware."""

    allowed_hosts: tuple[str, ...]
    allowed_origins: frozenset[str]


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
                if value is not None:
                    merged[key] = str(value)
        merged.update(os.environ)
        source: Mapping[str, str] = merged
    else:
        source = env

    hosts = tuple(
        dict.fromkeys(
            (
                *DEFAULT_ALLOWED_HOSTS,
                *_parse_csv(source.get("LOCAL_API_ALLOWED_HOSTS")),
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
    origins = frozenset(
        (
            *DEFAULT_VITE_ORIGINS,
            *serve_origins,
            *_parse_csv(source.get("LOCAL_API_ALLOWED_ORIGINS")),
        )
    )
    return LocalApiPolicy(allowed_hosts=hosts, allowed_origins=origins)


__all__ = [
    "DEFAULT_ALLOWED_HOSTS",
    "DEFAULT_VITE_ORIGINS",
    "UNSAFE_HTTP_METHODS",
    "LocalApiPolicy",
    "resolve_local_api_policy",
]
