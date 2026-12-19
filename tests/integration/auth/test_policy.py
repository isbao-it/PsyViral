"""GWT-10～12：服务端配额与策略版本选择。"""

from __future__ import annotations

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.domain.entities import (
    DomainError,
    PrincipalType,
    QuotaCheck,
    QuotaDimension,
    QuotaRejectReason,
    UsagePrincipal,
)
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.repositories.conftest import RepositoryRows


def _guest(rows: RepositoryRows, guest_id: str, limit: int, version: str) -> UsagePrincipal:
    """插入冻结额度/版本的游客并返回可信主体。"""
    rows.insert(
        "guest_devices",
        id=guest_id,
        fingerprint_hmac=f"hmac-{guest_id}",
        used_count=0,
        reserved_count=0,
        total_limit=limit,
        policy_version=version,
    )
    return UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id=guest_id)


def _user(
    rows: RepositoryRows,
    user_id: str,
    *,
    quota_enabled: bool,
    policy_key: str | None,
) -> UsagePrincipal:
    """插入带服务端配额开关/键的用户并返回可信主体。"""
    rows.insert(
        "users",
        id=user_id,
        normalized_email=f"{user_id}@example.invalid",
        password_hash="test-hash",
        role="USER",
        status="enabled",
        token_version=0,
        quota_enabled=quota_enabled,
        quota_policy_key=policy_key,
    )
    return UsagePrincipal(principal_type=PrincipalType.USER, user_id=user_id)


def _meter(factory: sessionmaker[Session], settings: Settings | None = None) -> UsageMeter:
    """组装只通过领域端口访问真库的04b服务。"""
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    policy = ServerQuotaPolicy(usage_repository=usage, identity_repository=identities)
    return UsageMeter(
        policy=policy,
        usage_repository=usage,
        identity_repository=identities,
        settings=settings or Settings(_env_file=None),
    )


def test_quota_uses_server_values_and_only_blocks_generation(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """客户端伪造值不能改变游客服务端额度，check只读且不能授权。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1", 2, "guest-v1")
    meter = _meter(auth_factory)

    first = meter.reserve(QuotaCheck(principal=guest, request_id="r1", task_type="generate"))
    second = meter.reserve(
        QuotaCheck(
            principal=guest,
            request_id="r2",
            task_type="generate",
            estimated_tokens=999_999,
        )
    )
    assert first.policy_version == second.policy_version == "guest-v1"
    before = rows.rows("SELECT * FROM usage_events ORDER BY id")
    decision = meter.check(QuotaCheck(principal=guest, request_id="r3", task_type="generate"))
    assert decision.allowed is False
    assert decision.reason is QuotaRejectReason.REQUEST_COUNT_EXCEEDED
    assert decision.dimension is QuotaDimension.REQUEST_COUNT
    assert decision.reservation_id is None
    assert rows.rows("SELECT * FROM usage_events ORDER BY id") == before
    with pytest.raises(DomainError) as exc_info:
        meter.reserve(QuotaCheck(principal=guest, request_id="r3", task_type="generate"))
    assert exc_info.value.code == "quota_exceeded"
    assert rows.count("usage_events") == 2
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(0, 2, 2)]


def test_policy_version_change_preserves_existing_events(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """旧设备和旧事件保持原版本，只有新设备采用当前建档版本。"""
    rows = RepositoryRows(auth_db)
    g1 = _guest(rows, "g1", 2, "v1")
    meter = _meter(auth_factory, Settings(_env_file=None, guest_quota_policy_version="v2"))
    old = meter.reserve(QuotaCheck(principal=g1, request_id="old", task_type="generate"))
    assert (
        meter.reserve(QuotaCheck(principal=g1, request_id="old", task_type="generate")).id == old.id
    )
    settled = meter.settle(g1, "old", [(1, 1, 0.1)])
    assert settled.policy_version == "v1"

    new_for_old_device = meter.reserve(
        QuotaCheck(principal=g1, request_id="new-g1", task_type="generate")
    )
    g2 = _guest(rows, "g2", 3, "v2")
    new_for_new_device = meter.reserve(
        QuotaCheck(principal=g2, request_id="new-g2", task_type="generate")
    )
    assert new_for_old_device.policy_version == "v1"
    assert new_for_new_device.policy_version == "v2"
    assert rows.rows("SELECT request_id,policy_version FROM usage_events ORDER BY request_id") == [
        ("new-g1", "v1"),
        ("new-g2", "v2"),
        ("old", "v1"),
    ]


def test_user_guest_system_policy_selection(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """USER/GUEST/SYSTEM独立选择策略，无法原子执行的策略必须拒绝。"""
    rows = RepositoryRows(auth_db)
    u1 = _user(rows, "u1", quota_enabled=False, policy_key=None)
    u2 = _user(rows, "u2", quota_enabled=True, policy_key=None)
    u3 = _user(rows, "u3", quota_enabled=True, policy_key="token-budget-v1")
    guest = _guest(rows, "g1", 1, "guest-v1")
    system = UsagePrincipal(principal_type=PrincipalType.SYSTEM)
    meter = _meter(auth_factory)

    assert meter.reserve(QuotaCheck(principal=u1, request_id="u1", task_type="generate"))
    meter.reserve(QuotaCheck(principal=guest, request_id="g1", task_type="generate"))
    assert (
        meter.reserve(
            QuotaCheck(principal=system, request_id="same", task_type="generate")
        ).principal_type
        is PrincipalType.SYSTEM
    )
    for principal, request_id, code in (
        (u2, "u2", "quota_policy_unavailable"),
        (u3, "u3", "quota_policy_unavailable"),
        (guest, "g2", "quota_exceeded"),
    ):
        with pytest.raises(DomainError) as exc_info:
            meter.reserve(
                QuotaCheck(principal=principal, request_id=request_id, task_type="generate")
            )
        assert exc_info.value.code == code
    assert (
        rows.scalar("SELECT count(*) FROM usage_events WHERE request_id IN ('u2','u3','g2')") == 0
    )
    assert rows.scalar("SELECT count(*) FROM usage_events") == 3
    assert rows.scalar("SELECT count(*) FROM usage_events WHERE principal_type='SYSTEM'") == 1
    assert rows.scalar("SELECT count(*) FROM usage_events WHERE user_id='u1'") == 1
