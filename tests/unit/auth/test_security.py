"""GWT-23：配置、显式时钟、稳定错误与秘密零泄露。"""

from __future__ import annotations

import json
import secrets
import traceback
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import get_type_hints

import pytest
from pydantic import SecretStr, ValidationError

import app.adapters.auth as auth_adapters
from app.adapters.auth import Argon2PasswordHasher, HmacGuestCredentialAdapter, JoseJwtAdapter
from app.core.config import Settings
from app.domain.entities import AccessTokenClaims, DomainError, UserIdentity


def _config_error_code(error: ValidationError) -> str:
    """读取由Settings验证器包装的稳定认证配置错误码。"""
    return error.errors()[0]["ctx"]["error"].code


def test_config_clock_and_errors_never_expose_secrets(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """九键、两密钥、后端失败和成功/失败对象均不得泄露动态秘密。"""
    hints = get_type_hints(Settings)
    expected_names = {
        "jwt_secret",
        "jwt_algorithm",
        "jwt_access_ttl_seconds",
        "jwt_issuer",
        "jwt_audience",
        "guest_device_hmac_secret",
        "guest_quota_policy_version",
        "quota_business_timezone",
        "failed_generation_policy",
    }
    assert expected_names <= set(Settings.model_fields)
    assert hints["jwt_secret"] == SecretStr | None
    assert hints["guest_device_hmac_secret"] == SecretStr | None
    defaults = Settings(_env_file=None)
    assert defaults.jwt_secret is None
    assert defaults.jwt_algorithm == "HS256"
    assert defaults.jwt_access_ttl_seconds == 3600
    assert defaults.jwt_issuer == "bao-kuan-xin-fa"
    assert defaults.jwt_audience == "bao-kuan-xin-fa-api"
    assert defaults.guest_device_hmac_secret is None
    assert defaults.guest_quota_policy_version == "guest-total-v1"
    assert defaults.quota_business_timezone == "Asia/Shanghai"
    assert defaults.failed_generation_policy == "SETTLE_AND_COUNT"

    secret_one = secrets.token_urlsafe(48)
    secret_two = secrets.token_urlsafe(48)
    settings = Settings(
        _env_file=None,
        jwt_secret=secret_one,
        guest_device_hmac_secret=secret_two,
        jwt_access_ttl_seconds=60,
    )
    assert secret_one != secret_two
    for invalid in (
        {"jwt_secret": "short", "guest_device_hmac_secret": secret_two},
        {"jwt_secret": secret_one, "guest_device_hmac_secret": "short"},
        {"jwt_secret": secret_one, "guest_device_hmac_secret": secret_one},
        {
            "jwt_secret": secret_one,
            "guest_device_hmac_secret": secret_two,
            "jwt_access_ttl_seconds": 0,
        },
        {"jwt_secret": secret_one, "guest_device_hmac_secret": secret_two, "jwt_issuer": ""},
        {"jwt_secret": secret_one, "guest_device_hmac_secret": secret_two, "jwt_audience": ""},
        {
            "jwt_secret": secret_one,
            "guest_device_hmac_secret": secret_two,
            "guest_quota_policy_version": "",
        },
        {
            "jwt_secret": secret_one,
            "guest_device_hmac_secret": secret_two,
            "jwt_algorithm": "RS256",
        },
    ):
        with pytest.raises(ValidationError) as exc_info:
            Settings(_env_file=None, **invalid)
        assert _config_error_code(exc_info.value) == "auth_configuration_invalid"

    for adapter_type in (JoseJwtAdapter, HmacGuestCredentialAdapter):
        with pytest.raises(DomainError) as exc_info:
            adapter_type(Settings(_env_file=None))
        assert exc_info.value.code == "auth_configuration_invalid"
    with pytest.raises(DomainError) as exc_info:
        JoseJwtAdapter(
            SimpleNamespace(
                jwt_secret=SecretStr(secret_one),
                jwt_algorithm="RS256",
                jwt_issuer="issuer",
                jwt_audience="audience",
            )
        )
    assert exc_info.value.code == "auth_configuration_invalid"
    with pytest.raises(DomainError) as exc_info:
        HmacGuestCredentialAdapter(
            SimpleNamespace(
                guest_device_hmac_secret=SecretStr(secret_two),
                jwt_issuer="",
                jwt_audience="audience",
            )
        )
    assert exc_info.value.code == "auth_configuration_invalid"
    with pytest.raises(DomainError) as exc_info:
        auth_adapters._require_secret(SecretStr("short"))
    assert exc_info.value.code == "auth_configuration_invalid"
    with pytest.raises(DomainError) as exc_info:
        auth_adapters._numeric_date(datetime(2026, 9, 16))
    assert exc_info.value.code == "invalid_token"
    for numeric_date in (True, 10**30):
        with pytest.raises(DomainError) as exc_info:
            auth_adapters._parse_numeric_date(numeric_date)
        assert exc_info.value.code == "invalid_token"
    with pytest.raises(DomainError) as exc_info:
        auth_adapters._b64decode("%")
    assert exc_info.value.code == "invalid_device_credential"

    hasher = Argon2PasswordHasher()
    password = secrets.token_urlsafe(24)
    password_hash = hasher.hash(password)
    assert hasher.verify(password, password_hash)
    now = datetime(2026, 9, 16, tzinfo=UTC)
    jwt_adapter = JoseJwtAdapter(settings)
    token = jwt_adapter.encode(
        AccessTokenClaims(
            sub="runtime-user",
            token_version=0,
            iss=settings.jwt_issuer,
            aud=settings.jwt_audience,
            iat=now,
            exp=now + timedelta(seconds=60),
        )
    )
    assert jwt_adapter.decode(token, now + timedelta(seconds=59)).sub == "runtime-user"
    with pytest.raises(DomainError) as token_error:
        jwt_adapter.decode(token, now + timedelta(seconds=60))
    assert token_error.value.code == "invalid_token"
    with pytest.raises(DomainError) as exc_info:
        jwt_adapter.decode(token, datetime(2026, 9, 16))
    assert exc_info.value.code == "invalid_token"
    public = UserIdentity(id="runtime-user", normalized_email="runtime@example.com", role="USER")
    assert set(public.model_dump()) == {"id", "normalized_email", "role"}

    class BrokenBackend:
        """模拟已导入但无法初始化的Argon2后端。"""

        def __init__(self, **kwargs: object) -> None:
            """按测试要求在初始化期失败。"""
            del kwargs
            raise RuntimeError("backend unavailable")

    monkeypatch.setattr(auth_adapters, "_Argon2PasswordHasher", BrokenBackend)
    with pytest.raises(DomainError) as backend_error:
        Argon2PasswordHasher()
    assert backend_error.value.code == "auth_backend_unavailable"
    monkeypatch.setattr(auth_adapters, "_Argon2PasswordHasher", None)
    with pytest.raises(DomainError) as backend_error:
        Argon2PasswordHasher()
    assert backend_error.value.code == "auth_backend_unavailable"

    guest_adapter = HmacGuestCredentialAdapter(settings)
    with pytest.raises(DomainError) as guest_error:
        guest_adapter.fingerprint("")
    assert guest_error.value.code == "invalid_device_credential"
    with pytest.raises(DomainError) as guest_error:
        guest_adapter.decode("%.%", now)
    assert guest_error.value.code == "invalid_device_credential"

    exposed_text = "\n".join(
        (
            repr(settings),
            json.dumps(settings.model_dump(mode="json")),
            repr(public),
            str(token_error.value),
            repr(token_error.value),
            "".join(
                traceback.format_exception(
                    type(token_error.value), token_error.value, token_error.value.__traceback__
                )
            ),
            caplog.text,
        )
    )
    for secret in (secret_one, secret_two, password, password_hash, token):
        assert secret not in exposed_text
