"""Tests for local API Host and Origin policy enforcement."""

from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from api_fakes import make_container, make_track
from starlette.middleware.cors import CORSMiddleware
from typer.testing import CliRunner

from presentation.api import create_app
from presentation.api.host_origin_policy import (
    LocalApiPolicy,
    resolve_local_api_policy,
)
from presentation.cli.commands import app as cli_app


def test_resolve_local_api_policy_defaults_and_serve_port() -> None:
    policy = resolve_local_api_policy(env={})
    assert isinstance(policy, LocalApiPolicy)
    assert policy.allowed_hosts == ("127.0.0.1", "localhost", "[::1]")
    assert policy.allowed_origins == frozenset(
        {"http://127.0.0.1:5173", "http://localhost:5173"}
    )

    served = resolve_local_api_policy(env={}, serve_port=8000)
    assert "http://127.0.0.1:8000" in served.allowed_origins
    assert "http://localhost:8000" in served.allowed_origins
    assert "http://[::1]:8000" in served.allowed_origins


@pytest.mark.parametrize(
    "bad_host",
    [
        "*",
        "*.example.com",
        "0.0.0.0",
        "[::]",
        "example.com:8000",
        "[::1]:8000",
        "http://example.com",
        "example.com/api",
    ],
)
def test_resolve_local_api_policy_rejects_wildcards_ports_and_schemes(
    bad_host: str,
) -> None:
    with pytest.raises(ValueError):
        resolve_local_api_policy(env={"LOCAL_API_ALLOWED_HOSTS": bad_host})


async def test_app_uses_pure_asgi_origin_middleware_and_503_when_dist_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from starlette.middleware.base import BaseHTTPMiddleware

    import presentation.api.app as app_mod

    unbuilt_frontend = tmp_path / "frontend"
    unbuilt_frontend.mkdir()
    (unbuilt_frontend / "package.json").write_text('{"secret": true}', encoding="utf-8")
    monkeypatch.setattr(app_mod, "FRONTEND_DIR", unbuilt_frontend)

    app = create_app(container=make_container())
    assert all(
        not issubclass(m.cls, BaseHTTPMiddleware) for m in app.user_middleware
    )
    trusted = next(
        m for m in app.user_middleware if m.cls.__name__ == "TrustedHostMiddleware"
    )
    assert trusted.kwargs.get("www_redirect") is False

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        root_res = await client.get("/")
        assert root_res.status_code == 503
        pkg_res = await client.get("/package.json")
        assert pkg_res.status_code == 503
        health_res = await client.get("/api/health")
        assert health_res.status_code == 200


def test_resolve_local_api_policy_reads_temp_dotenv_and_os_environ_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "LOCAL_API_ALLOWED_HOSTS=box.tailnet.ts.net, ignored-until-overridden.local",
                "LOCAL_API_ALLOWED_ORIGINS=https://box.tailnet.ts.net, https://dotenv-only.local",
            ]
        ),
        encoding="utf-8",
    )

    # Without os.environ override, .env values extend defaults cleanly.
    monkeypatch.delenv("LOCAL_API_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("LOCAL_API_ALLOWED_ORIGINS", raising=False)
    from_file = resolve_local_api_policy(serve_port=8000, repo_root=tmp_path)
    assert "box.tailnet.ts.net" in from_file.allowed_hosts
    assert "https://box.tailnet.ts.net" in from_file.allowed_origins
    assert "LOCAL_API_ALLOWED_HOSTS" not in os.environ

    # os.environ wins over .env on conflict without mutating env defaults.
    monkeypatch.setenv("LOCAL_API_ALLOWED_HOSTS", "override.tailnet.ts.net")
    monkeypatch.setenv("LOCAL_API_ALLOWED_ORIGINS", "https://override.tailnet.ts.net")
    overridden = resolve_local_api_policy(serve_port=8000, repo_root=tmp_path)
    assert "override.tailnet.ts.net" in overridden.allowed_hosts
    assert "box.tailnet.ts.net" not in overridden.allowed_hosts
    assert "https://override.tailnet.ts.net" in overridden.allowed_origins
    assert "https://box.tailnet.ts.net" not in overridden.allowed_origins
    # Defaults remain present.
    assert "127.0.0.1" in overridden.allowed_hosts
    assert "http://localhost:5173" in overridden.allowed_origins


async def test_host_and_origin_middleware_enforcement() -> None:
    policy = resolve_local_api_policy(
        env={
            "LOCAL_API_ALLOWED_HOSTS": "my-rig.tailnet.ts.net",
            "LOCAL_API_ALLOWED_ORIGINS": "https://my-rig.tailnet.ts.net",
        },
        serve_port=8000,
    )
    container = make_container(tracks=[make_track("itunes:1", title="One", artist="Artist")])
    app = create_app(container=container, policy=policy)

    assert all(m.cls is not CORSMiddleware for m in app.user_middleware)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
    ) as client:
        # Hostile Host -> 400
        bad_get = await client.get("/api/health", headers={"Host": "evil.example"})
        assert bad_get.status_code == 400
        bad_post = await client.post(
            "/api/catalog/blacklist",
            json={"kind": "artist", "name": "Spam"},
            headers={"Host": "evil.example"},
        )
        assert bad_post.status_code == 400

        # Cross-origin unsafe methods -> 403
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            resp = await client.request(
                method,
                "/api/catalog/blacklist",
                headers={"Origin": "http://evil.example"},
            )
            assert resp.status_code == 403, f"{method} should reject cross-origin with 403"

        # GET unaffected regardless of Origin
        get_resp = await client.get(
            "/api/health",
            headers={"Origin": "http://evil.example"},
        )
        assert get_resp.status_code == 200

        # No-Origin POST (CLI / curl) -> 200
        no_origin = await client.post(
            "/api/catalog/blacklist",
            json={"kind": "artist", "name": "NoOriginDJ"},
        )
        assert no_origin.status_code == 200

        # Allowed localhost / Vite / serve_port / extra origins -> 200
        for origin in (
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://127.0.0.1:8000",
            "https://my-rig.tailnet.ts.net",
        ):
            ok_resp = await client.patch(
                "/api/tracks/itunes:1/heard",
                json={"heard": True},
                headers={"Origin": origin},
            )
            assert ok_resp.status_code == 200

        # Extra env-supplied Host accepted
        extra_host_resp = await client.get(
            "/api/health",
            headers={"Host": "my-rig.tailnet.ts.net"},
        )
        assert extra_host_resp.status_code == 200

        # Explicit IPv6 Host [::1] and Origin http://[::1]:8000 accepted
        ipv6_resp = await client.patch(
            "/api/tracks/itunes:1/heard",
            json={"heard": False},
            headers={
                "Host": "[::1]",
                "Origin": "http://[::1]:8000",
            },
        )
        assert ipv6_resp.status_code == 200


def test_cli_serve_resolves_policy_with_serve_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import presentation.api as api_pkg
    import presentation.api.server as api_server

    captured: dict[str, object] = {}
    orig_create_app = api_pkg.create_app

    def fake_create_app(*args, **kwargs):
        captured["policy"] = kwargs.get("policy")
        return orig_create_app(container=make_container(), **kwargs)

    class _DummyServer:
        def __init__(self, app, **kwargs):
            captured["server_app"] = app
            captured["server_kwargs"] = kwargs

        def run(self) -> None:
            captured["ran"] = True

    monkeypatch.setattr(api_pkg, "create_app", fake_create_app)
    monkeypatch.setattr(api_server, "create_uvicorn_server", _DummyServer)

    runner = CliRunner()
    result = runner.invoke(cli_app, ["serve", "--host", "127.0.0.1", "--port", "8765"])
    assert result.exit_code == 0, result.output
    assert captured.get("ran") is True
    policy = captured.get("policy")
    assert isinstance(policy, LocalApiPolicy)
    assert "http://127.0.0.1:8765" in policy.allowed_origins
    assert "http://localhost:8765" in policy.allowed_origins
    assert "http://[::1]:8765" in policy.allowed_origins
