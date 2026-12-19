"""12f：前端联调来源配置、严格Origin与同源边界。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine

import app.main as main_module
from app.core.config import Settings
from app.domain.entities import DomainError
from app.main import create_app
from tests.api.test_12_02_auth_cookie_csrf import _runtime

DEFAULT_ALLOWED_ORIGINS = (
    "https://testserver",
    "http://127.0.0.1:8012",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
)


def test_settings_default_and_json_override_preserve_exact_origin_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认四项固定，JSON环境值不归一化并按原顺序进入tuple。"""
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.allowed_origins == DEFAULT_ALLOWED_ORIGINS
    assert defaults.cookie_secure is True

    monkeypatch.setenv(
        "ALLOWED_ORIGINS",
        '["https://frontend.example","http://localhost:5173"]',
    )
    monkeypatch.setenv("COOKIE_SECURE", "false")
    overridden = Settings(_env_file=None)
    assert overridden.allowed_origins == (
        "https://frontend.example",
        "http://localhost:5173",
    )
    assert overridden.cookie_secure is False


@pytest.mark.parametrize(
    "raw_value",
    [
        "[]",
        '[""]',
        '["https://same.example","https://same.example"]',
        '["*"]',
        '["null"]',
        "null",
        '["ftp://example.com"]',
        '["https://user@example.com"]',
        '["https://example.com/path"]',
        '["https://example.com?query=1"]',
        '["https://example.com#fragment"]',
        '["https://example.com:not-a-port"]',
    ],
)
def test_invalid_allowed_origins_fail_closed_with_existing_error(
    monkeypatch: pytest.MonkeyPatch,
    raw_value: str,
) -> None:
    """空、重复、通配和非Origin配置必须使启动配置失败。"""
    monkeypatch.setenv("ALLOWED_ORIGINS", raw_value)
    with pytest.raises((DomainError, ValidationError)) as caught:
        Settings(_env_file=None)
    assert "auth_configuration_invalid" in str(caught.value)


def test_create_app_uses_settings_origins_without_composition_root_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无覆盖应用也只使用Settings提供的来源集合。"""
    configured = Settings(
        _env_file=None,
        allowed_origins=("https://configured.example",),
    )
    monkeypatch.setattr(main_module, "Settings", lambda: configured)
    application = main_module.create_app()
    assert application.state.api_runtime.allowed_origins == ("https://configured.example",)


@pytest.mark.parametrize(
    ("origin", "email"),
    [
        ("http://localhost:5173", "localhost@origin.test"),
        ("http://127.0.0.1:5173", "loopback@origin.test"),
    ],
)
def test_vite_origins_are_allowed_by_exact_match(
    migrated_db: Engine,
    origin: str,
    email: str,
) -> None:
    """Vite的localhost与127入口仅在逐字命中白名单时放行。"""
    runtime = replace(_runtime(migrated_db), allowed_origins=(origin,))
    with TestClient(create_app(runtime), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": "valid-password"},
        )
        assert registered.status_code == 201
        response = client.post(
            "/api/v1/auth/logout",
            headers={"Origin": origin, "X-CSRF-Token": client.cookies["csrf_token"]},
        )
    assert response.status_code == 204


@pytest.mark.parametrize(
    "origin",
    [
        "HTTP://localhost:5173",
        "http://localhost:5173/",
        "https://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:8012",
        None,
    ],
)
def test_similar_or_missing_origins_are_rejected_without_logout(
    migrated_db: Engine,
    origin: str | None,
) -> None:
    """大小写、斜杠、协议、主机、端口变化及缺失Origin均固定403。"""
    runtime = replace(
        _runtime(migrated_db),
        allowed_origins=("http://localhost:5173",),
    )
    with TestClient(create_app(runtime), base_url="https://testserver") as client:
        registered = client.post(
            "/api/v1/auth/register",
            json={"email": "strict-origin@example.test", "password": "valid-password"},
        )
        assert registered.status_code == 201
        headers = {"X-CSRF-Token": client.cookies["csrf_token"]}
        if origin is not None:
            headers["Origin"] = origin
        denied = client.post("/api/v1/auth/logout", headers=headers)
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "permission_denied"
        assert client.get("/api/v1/auth/me").status_code == 200
