"""卡12g身份仓储：0003真库上的原子换密CAS与冻结基线。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app.adapters.auth import Argon2PasswordHasher
from app.api.routes import router
from app.domain.entities import DomainError
from app.domain.ports import IdentityRepositoryPort
from app.repositories.identity import IdentityRepository

ROOT = Path(__file__).parents[3]


def _seed_user(
    rows: Any,
    user_id: str,
    password_hash: str,
    *,
    status: str = "enabled",
    token_version: int = 0,
) -> None:
    """经既有RepositoryRows夹具插入完整用户行，不直连ORM。"""
    rows.insert(
        "users",
        id=user_id,
        normalized_email=f"{user_id}@example.invalid",
        password_hash=password_hash,
        role="USER",
        status=status,
        token_version=token_version,
        quota_enabled=0,
    )


def test_identity_repository_change_password_is_atomic_and_cas_guarded(
    repository_factory, repository_rows
) -> None:
    """单条条件UPDATE同时换哈希并递增版本；失配/停用/不存在零写并invalid_token。"""
    repository = IdentityRepository(repository_factory)
    hasher = Argon2PasswordHasher()
    old_secret = "旧密-令牌-Ä"
    new_secret = "新密-令牌-ß"
    old_hash = hasher.hash(old_secret)
    new_hash = hasher.hash(new_secret)
    _seed_user(repository_rows, "cas-user", old_hash)
    _seed_user(repository_rows, "disabled-user", old_hash, status="disabled")

    updated = repository.change_password("cas-user", 0, new_hash)
    assert updated.token_version == 1
    assert updated.password_hash == new_hash

    # 生产仓储回读：哈希与版本来自同一次提交。
    readback = repository.get_user_by_id("cas-user")
    assert readback is not None
    assert (readback.token_version, readback.password_hash) == (1, new_hash)
    assert hasher.verify(new_secret, readback.password_hash)
    assert not hasher.verify(old_secret, readback.password_hash)
    assert repository_rows.rows(
        "SELECT password_hash, token_version FROM users WHERE id='cas-user'"
    ) == [(new_hash, 1)]

    # 旧expected版本（并发失配）不得覆盖较新的安全状态。
    stale_hash = hasher.hash("stale-secret")
    with pytest.raises(DomainError) as stale:
        repository.change_password("cas-user", 0, stale_hash)
    assert stale.value.code == "invalid_token"
    assert repository_rows.rows(
        "SELECT password_hash, token_version FROM users WHERE id='cas-user'"
    ) == [(new_hash, 1)]

    # disabled与不存在同样零写且归因为invalid_token。
    with pytest.raises(DomainError) as disabled:
        repository.change_password("disabled-user", 0, stale_hash)
    assert disabled.value.code == "invalid_token"
    with pytest.raises(DomainError) as missing:
        repository.change_password("missing-user", 0, stale_hash)
    assert missing.value.code == "invalid_token"
    assert repository_rows.rows(
        "SELECT password_hash, token_version FROM users WHERE id='disabled-user'"
    ) == [(old_hash, 0)]
    assert repository_rows.scalar("SELECT count(*) FROM users WHERE id='missing-user'") == 0


def test_12g_contracts_freeze_port_route_and_physical_baseline(repository_db) -> None:
    """身份端口11方法、38路由、40表/208物理名/0003 head与零0004保持冻结。"""
    identity_methods = {
        name
        for name, value in IdentityRepositoryPort.__dict__.items()
        if callable(value) and not name.startswith("_")
    }
    assert identity_methods == {
        "create_user",
        "get_user_by_normalized_email",
        "get_user_by_id",
        "increment_token_version",
        "change_password",
        "get_or_create_guest_device",
        "get_guest_device",
        "create_or_promote_admin",
        "list_users",
        "set_role",
        "set_status",
    }
    assert len(identity_methods) == 11

    routes = [route for route in router.routes if getattr(route, "methods", None)]
    assert len(routes) == 38

    inspector = sa_inspect(repository_db)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    names: set[str] = set()
    for table in sorted(tables):
        names.add(inspector.get_pk_constraint(table)["name"])
        for constraint in inspector.get_unique_constraints(table):
            names.add(constraint["name"])
        for index in inspector.get_indexes(table):
            names.add(index["name"])
        for constraint in inspector.get_check_constraints(table):
            names.add(constraint["name"])
        for constraint in inspector.get_foreign_keys(table):
            names.add(constraint["name"])
    assert len(tables) == 40
    assert len(names) == 208
    with repository_db.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
            "0003_usage_event_idempotency_scope"
        )
    assert list((ROOT / "migrations" / "versions").glob("0004_*.py")) == []
