"""GWT-01B：0003、最终身份计量契约与分层基线。"""

from __future__ import annotations

import ast
import inspect
from collections import Counter
from pathlib import Path

from sqlalchemy import Engine, text
from sqlalchemy import inspect as sa_inspect

from app.core.config import Settings
from app.db.base import Base
from app.domain.entities import (
    AccessTokenClaims,
    AdminBootstrapResult,
    GuestCredentialClaims,
    GuestDeviceCreate,
    GuestDeviceRecord,
    ManagedUser,
    ManagedUserPage,
    QuotaCheck,
    QuotaDecision,
    QuotaDimension,
    QuotaRejectReason,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
    UserAuthRecord,
    UserCreate,
    UserIdentity,
    UserListQuery,
)
from app.domain.ports import (
    GuestCredentialPort,
    IdentityRepositoryPort,
    JwtPort,
    PasswordHasherPort,
    QuotaPolicyPort,
    UsageRepositoryPort,
)

ROOT = Path(__file__).parents[3]


def _methods(protocol: type) -> set[str]:
    """返回Protocol自身声明的公开方法。"""
    return {
        name
        for name, member in protocol.__dict__.items()
        if callable(member) and not name.startswith("_")
    }


def test_auth_contracts_preserve_0003_and_layering(auth_db: Engine) -> None:
    """最终身份计量契约必须保持0003物理对象、Usage契约和依赖方向不变。"""
    inspector = sa_inspect(auth_db)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    names: set[str] = set()
    counts: Counter[str] = Counter()
    for table in sorted(tables):
        pk = inspector.get_pk_constraint(table)
        names.add(pk["name"])
        counts["PK"] += 1
        for constraint in inspector.get_unique_constraints(table):
            names.add(constraint["name"])
            counts["UQ"] += 1
        for index in inspector.get_indexes(table):
            names.add(index["name"])
            counts["UQ" if index.get("unique") else "IX"] += 1
        for constraint in inspector.get_check_constraints(table):
            names.add(constraint["name"])
            counts["CK"] += 1
        for constraint in inspector.get_foreign_keys(table):
            names.add(constraint["name"])
            counts["FK"] += 1

    assert len(tables) == 40
    assert counts == Counter({"PK": 40, "UQ": 35, "IX": 26, "CK": 23, "FK": 84})
    assert len(names) == 208
    assert len(Base.metadata.tables) == 40
    with auth_db.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
            "0003_usage_event_idempotency_scope"
        )
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar_one().lower() == "wal"
        assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []

    assert _methods(IdentityRepositoryPort) == {
        "create_or_promote_admin",
        "create_user",
        "get_user_by_normalized_email",
        "get_user_by_id",
        "increment_token_version",
        "change_password",
        "get_or_create_guest_device",
        "get_guest_device",
        "list_users",
        "set_role",
        "set_status",
    }
    assert _methods(PasswordHasherPort) == {"hash", "verify"}
    assert _methods(JwtPort) == {"encode", "decode"}
    assert _methods(GuestCredentialPort) == {"fingerprint", "encode", "decode"}
    assert _methods(QuotaPolicyPort) == {"check", "reserve", "settle", "release"}
    assert _methods(UsageRepositoryPort) == {
        "get_by_request_id",
        "reserve",
        "settle",
        "release",
    }
    expected_fields = {
        UserCreate: [
            "id",
            "normalized_email",
            "password_hash",
            "quota_enabled",
            "quota_policy_key",
        ],
        UserAuthRecord: [
            "id",
            "normalized_email",
            "password_hash",
            "role",
            "status",
            "token_version",
            "quota_enabled",
            "quota_policy_key",
            "created_at",
        ],
        UserIdentity: ["id", "normalized_email", "role"],
        ManagedUser: ["id", "normalized_email", "role", "status", "created_at"],
        UserListQuery: ["cursor", "limit", "role", "status"],
        ManagedUserPage: ["items", "next_cursor"],
        AdminBootstrapResult: [
            "user",
            "created",
            "role_changed",
            "status_changed",
            "password_reset",
        ],
        GuestDeviceCreate: ["id", "fingerprint_hmac", "total_limit", "policy_version"],
        GuestDeviceRecord: [
            "id",
            "fingerprint_hmac",
            "used_count",
            "reserved_count",
            "total_limit",
            "policy_version",
            "created_at",
            "last_seen_at",
        ],
        AccessTokenClaims: ["sub", "token_version", "iss", "aud", "iat", "exp"],
        GuestCredentialClaims: ["device_id", "fingerprint_hmac", "iss", "aud", "iat"],
        QuotaCheck: ["principal", "request_id", "task_type", "estimated_tokens"],
        QuotaDecision: ["allowed", "reason", "dimension", "reservation_id"],
    }
    for dto, fields in expected_fields.items():
        assert list(dto.model_fields) == fields
    assert set(QuotaDimension) == {QuotaDimension.REQUEST_COUNT, QuotaDimension.TOKEN}
    assert set(QuotaRejectReason) == {
        QuotaRejectReason.REQUEST_COUNT_EXCEEDED,
        QuotaRejectReason.TOKEN_BUDGET_EXCEEDED,
    }
    decision = QuotaDecision(allowed=True)
    assert decision.reason is decision.dimension is decision.reservation_id is None
    assert list(UsagePrincipal.model_fields) == ["principal_type", "user_id", "guest_device_id"]
    assert list(UsageReservation.model_fields) == [
        "principal",
        "request_id",
        "policy_version",
        "reserved_tokens",
        "session_id",
    ]
    assert list(UsageSettlement.model_fields) == [
        "principal",
        "request_id",
        "business_date",
        "input_tokens",
        "output_tokens",
        "estimated_cost",
    ]
    assert str(inspect.signature(UsageRepositoryPort.get_by_request_id)) == (
        "(self, principal: 'UsagePrincipal', request_id: 'str') -> 'UsageEvent | None'"
    )
    assert str(inspect.signature(QuotaPolicyPort.check)) == (
        "(self, request: 'QuotaCheck') -> 'QuotaDecision'"
    )
    settings = Settings(_env_file=None)
    assert settings.quota_business_timezone == "Asia/Shanghai"
    assert settings.failed_generation_policy == "SETTLE_AND_COUNT"
    for field in (
        "jwt_secret",
        "jwt_algorithm",
        "jwt_access_ttl_seconds",
        "jwt_issuer",
        "jwt_audience",
        "guest_device_hmac_secret",
        "guest_quota_policy_version",
        "quota_business_timezone",
        "failed_generation_policy",
    ):
        assert field in Settings.model_fields

    for relative in (
        "app/services/auth.py",
        "app/services/usage.py",
        "app/domain/entities.py",
        "app/domain/ports.py",
    ):
        tree = ast.parse((ROOT / relative).read_text(encoding="utf-8"))
        imported = {
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        } | {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        assert not any(name.startswith("sqlalchemy") for name in imported)
        if relative.startswith("app/domain"):
            assert not any(name.startswith("app.repositories") for name in imported)
