"""GWT-24：计量入口会话归属与非生成边界。"""

from __future__ import annotations

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.domain.entities import (
    ChatSession,
    DomainError,
    PrincipalType,
    QuotaCheck,
    SessionOwner,
    UsagePrincipal,
)
from app.repositories import SessionRepository
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.repositories.conftest import FixedClock, RepositoryRows


def _meter(factory: sessionmaker[Session], sessions: SessionRepository) -> UsageMeter:
    """组装带真实会话归属端口的计量服务。"""
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    return UsageMeter(
        policy=ServerQuotaPolicy(usage_repository=usage, identity_repository=identities),
        usage_repository=usage,
        identity_repository=identities,
        session_repository=sessions,
        settings=Settings(_env_file=None),
    )


def test_usage_session_ownership_and_non_generation_boundary(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """归属须先于幂等/策略，额度耗尽不影响既有可信身份。"""
    rows = RepositoryRows(auth_db)
    rows.user("u1")
    rows.user("u2")
    for guest_id in ("g1", "g2"):
        rows.insert(
            "guest_devices",
            id=guest_id,
            fingerprint_hmac=f"hmac-{guest_id}",
            used_count=0,
            reserved_count=0,
            total_limit=1,
            policy_version="guest-v1",
        )
    u1 = UsagePrincipal(principal_type=PrincipalType.USER, user_id="u1")
    u2 = UsagePrincipal(principal_type=PrincipalType.USER, user_id="u2")
    g1 = UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="g1")
    g2 = UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="g2")
    sessions = SessionRepository(auth_factory, FixedClock())
    sessions.create(ChatSession(id="s-u1", owner=SessionOwner(user_id="u1"), title="U1"))
    sessions.create(ChatSession(id="s-u2", owner=SessionOwner(user_id="u2"), title="U2"))
    sessions.create(ChatSession(id="s-g1", owner=SessionOwner(guest_device_id="g1"), title="G1"))
    sessions.create(ChatSession(id="s-g2", owner=SessionOwner(guest_device_id="g2"), title="G2"))
    sessions.create(ChatSession(id="s-deleted", owner=SessionOwner(user_id="u1"), title="删"))
    sessions.soft_delete("s-deleted", SessionOwner(user_id="u1"), 1)
    meter = _meter(auth_factory, sessions)

    assert (
        meter.reserve(
            QuotaCheck(principal=u1, request_id="valid-u", task_type="generate"),
            session_id="s-u1",
        ).session_id
        == "s-u1"
    )
    assert (
        meter.reserve(
            QuotaCheck(principal=g1, request_id="valid-g", task_type="generate"),
            session_id="s-g1",
        ).session_id
        == "s-g1"
    )

    # 先建立同键事件，再用外来会话重放；若幂等先于归属，这里会错误放行。
    meter.reserve(QuotaCheck(principal=u1, request_id="order", task_type="generate"))
    before_events = rows.rows("SELECT * FROM usage_events ORDER BY id")
    before_daily = rows.rows("SELECT * FROM usage_daily ORDER BY business_date")
    before_guests = rows.rows(
        "SELECT id,used_count,reserved_count,total_limit FROM guest_devices ORDER BY id"
    )
    invalid = (
        (u1, "s-u2", "order"),
        (u1, "missing", "missing-u"),
        (u1, "s-deleted", "deleted-u"),
        (g1, "s-g2", "foreign-g"),
        (g2, "s-g1", "foreign-g2"),
        (u2, "s-g1", "cross-kind"),
    )
    for principal, session_id, request_id in invalid:
        with pytest.raises(DomainError) as exc_info:
            meter.reserve(
                QuotaCheck(
                    principal=principal,
                    request_id=request_id,
                    task_type="generate",
                ),
                session_id=session_id,
            )
        assert exc_info.value.code == "not_found"
        assert rows.rows("SELECT * FROM usage_events ORDER BY id") == before_events
        assert rows.rows("SELECT * FROM usage_daily ORDER BY business_date") == before_daily
        assert (
            rows.rows(
                "SELECT id,used_count,reserved_count,total_limit FROM guest_devices ORDER BY id"
            )
            == before_guests
        )

    # 游客已满只阻止新生成；可信主体本身仍保持有效且不需要HTTP/CRUD接线。
    assert g1 == UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="g1")
    with pytest.raises(DomainError) as exc_info:
        meter.reserve(QuotaCheck(principal=g1, request_id="full", task_type="generate"))
    assert exc_info.value.code == "quota_exceeded"
