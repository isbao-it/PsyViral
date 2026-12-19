"""GWT-08～09：游客HMAC绑定与注册不迁历史。"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.auth import HmacGuestCredentialAdapter
from app.core.config import Settings
from app.db.models import ChatSession as ChatSessionRow
from app.db.session import session_scope
from app.domain.entities import (
    DomainError,
    GuestDeviceCreate,
    PrincipalType,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
)
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.auth import AuthService


def test_guest_credentials_bind_hmac_and_reject_tampering(
    auth_db: Engine,
    auth_service: AuthService,
    auth_settings: Settings,
    auth_clock: Any,
    identity_repository: IdentityRepository,
) -> None:
    """游客凭证只绑定随机原始设备秘密与数据库HMAC，篡改不得补发行。"""
    raw_device_id, token = auth_service.issue_guest_credential()
    principal = auth_service.guest_principal(raw_device_id, token)
    adapter = HmacGuestCredentialAdapter(auth_settings)
    claims = adapter.decode(token, auth_clock.now())
    assert principal == UsagePrincipal(
        principal_type=PrincipalType.GUEST,
        guest_device_id=claims.device_id,
    )
    assert auth_settings.guest_device_hmac_secret is not None
    expected = hmac.new(
        auth_settings.guest_device_hmac_secret.get_secret_value().encode(),
        raw_device_id.encode(),
        hashlib.sha256,
    ).hexdigest()
    assert claims.fingerprint_hmac == expected
    assert auth_settings.jwt_secret is not None
    wrong_digest = hmac.new(
        auth_settings.jwt_secret.get_secret_value().encode(),
        raw_device_id.encode(),
        hashlib.sha256,
    ).hexdigest()
    assert claims.fingerprint_hmac != wrong_digest

    with auth_db.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT id, fingerprint_hmac, used_count, reserved_count, total_limit, "
                "policy_version FROM guest_devices"
            )
        ).all()
    assert rows == [
        (
            claims.device_id,
            expected,
            0,
            0,
            auth_settings.guest_total_limit,
            auth_settings.guest_quota_policy_version,
        )
    ]
    assert raw_device_id not in {str(value) for value in rows[0]}
    assert token not in {str(value) for value in rows[0]}
    assert auth_service.guest_principal(raw_device_id, token) == principal
    command = GuestDeviceCreate(
        id=claims.device_id,
        fingerprint_hmac=claims.fingerprint_hmac,
        total_limit=auth_settings.guest_total_limit,
        policy_version=auth_settings.guest_quota_policy_version,
    )
    assert identity_repository.get_or_create_guest_device(command).id == claims.device_id
    with pytest.raises(DomainError) as exc_info:
        identity_repository.get_or_create_guest_device(
            command.model_copy(update={"fingerprint_hmac": claims.fingerprint_hmac + "x"})
        )
    assert exc_info.value.code == "invalid_device_credential"
    assert identity_repository.get_guest_device("missing-device") is None

    raw_two, token_two = auth_service.issue_guest_credential()
    with auth_db.connect() as connection:
        baseline_count = connection.execute(text("SELECT count(*) FROM guest_devices")).scalar_one()
    token_prefix, signature = token.rsplit(".", 1)
    # 为什么：末尾字符可能只改变base64url填充位；改签名首字符才能保证签名字节变化。
    tampered_signature = ("A" if signature[0] != "A" else "B") + signature[1:]
    tampered_token = f"{token_prefix}.{tampered_signature}"
    for raw, credential in (
        (raw_device_id + "x", token),
        (raw_device_id, tampered_token),
        (raw_two, token),
        (raw_device_id, token_two),
    ):
        with pytest.raises(DomainError) as exc_info:
            auth_service.guest_principal(raw, credential)
        assert exc_info.value.code == "invalid_device_credential"
    with auth_db.connect() as connection:
        assert (
            connection.execute(text("SELECT count(*) FROM guest_devices")).scalar_one()
            == baseline_count
        )
    with auth_db.begin() as connection:
        connection.execute(
            text("UPDATE guest_devices SET used_count=total_limit WHERE id=:device_id"),
            {"device_id": claims.device_id},
        )
    assert auth_service.guest_principal(raw_device_id, token) == principal


def test_registration_preserves_guest_history_and_quota(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
    auth_service: AuthService,
    password: str,
) -> None:
    """游客注册只增用户，不迁会话、事件、日桶或设备历史额度。"""
    raw_device_id, guest_token = auth_service.issue_guest_credential()
    guest_principal = auth_service.guest_principal(raw_device_id, guest_token)
    assert guest_principal.guest_device_id is not None
    with session_scope(auth_factory) as database:
        database.add(
            ChatSessionRow(
                id="guest-session-1",
                user_id=None,
                guest_device_id=guest_principal.guest_device_id,
                title="guest history",
                revision=1,
            )
        )
    usage = UsageRepository(auth_factory)
    for index in range(2):
        request_id = f"guest-settled-{index}"
        usage.reserve(
            UsageReservation(
                principal=guest_principal,
                request_id=request_id,
                policy_version="guest-total-v1",
                session_id="guest-session-1",
            )
        )
        usage.settle(
            UsageSettlement(
                principal=guest_principal,
                request_id=request_id,
                business_date="2026-09-16",
                input_tokens=2,
                output_tokens=1,
                estimated_cost=0.5,
            )
        )
    usage.reserve(
        UsageReservation(
            principal=guest_principal,
            request_id="guest-reserved",
            policy_version="guest-total-v1",
            session_id="guest-session-1",
        )
    )
    with auth_db.connect() as connection:
        guest_before = connection.execute(
            text(
                "SELECT used_count,reserved_count,total_limit,policy_version "
                "FROM guest_devices WHERE id=:device_id"
            ),
            {"device_id": guest_principal.guest_device_id},
        ).one()
        events_before = connection.execute(text("SELECT * FROM usage_events ORDER BY id")).all()
        daily_before = connection.execute(text("SELECT * FROM usage_daily")).all()
        session_before = connection.execute(
            text("SELECT user_id,guest_device_id FROM chat_sessions WHERE id='guest-session-1'")
        ).one()
    assert tuple(guest_before[:3]) == (2, 1, 5)

    user = auth_service.register("from-guest@example.com", password)
    with auth_db.connect() as connection:
        assert connection.execute(text("SELECT count(*) FROM users")).scalar_one() == 1
        assert (
            connection.execute(
                text("SELECT user_id,guest_device_id FROM chat_sessions WHERE id='guest-session-1'")
            ).one()
            == session_before
        )
        assert (
            connection.execute(text("SELECT * FROM usage_events ORDER BY id")).all()
            == events_before
        )
        assert connection.execute(text("SELECT * FROM usage_daily")).all() == daily_before
        assert (
            connection.execute(
                text(
                    "SELECT used_count,reserved_count,total_limit,policy_version "
                    "FROM guest_devices WHERE id=:device_id"
                ),
                {"device_id": guest_principal.guest_device_id},
            ).one()
            == guest_before
        )
    assert auth_service.guest_principal(raw_device_id, guest_token) == guest_principal

    user_principal = UsagePrincipal(principal_type=PrincipalType.USER, user_id=user.id)
    usage.reserve(
        UsageReservation(
            principal=user_principal,
            request_id="user-independent",
            policy_version="closed-test",
        )
    )
    usage.settle(
        UsageSettlement(
            principal=user_principal,
            request_id="user-independent",
            business_date="2026-09-16",
        )
    )
    with auth_db.connect() as connection:
        assert (
            connection.scalar(
                select(ChatSessionRow.id).where(
                    ChatSessionRow.id == "guest-session-1",
                    ChatSessionRow.user_id == user.id,
                )
            )
            is None
        )
        assert connection.execute(
            text("SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id=:id"),
            {"id": guest_principal.guest_device_id},
        ).one() == (2, 1, 5)
