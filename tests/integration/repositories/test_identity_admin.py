"""卡12c身份仓储在0003真SQLite上的管理员增量测试。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from app.domain.entities import DomainError, Role, UserCreate, UserListQuery, UserStatus
from app.repositories.identity import IdentityRepository

NOW = datetime(2026, 9, 19, 8, 0, tzinfo=UTC)


def _seed_user(rows, user_id: str, *, role: str = "USER", status: str = "enabled") -> None:
    """经既有RepositoryRows夹具插入完整用户种子行。"""
    rows.insert(
        "users",
        id=user_id,
        normalized_email=f"{user_id}@example.com",
        password_hash=f"hash-{user_id}",
        role=role,
        status=status,
        token_version=0,
        quota_enabled=0,
        created_at=NOW,
    )


def _command(user_id: str, email: str, password_hash: str = "new-hash") -> UserCreate:
    """构造保持五字段不变的身份创建命令。"""
    return UserCreate(
        id=user_id,
        normalized_email=email,
        password_hash=password_hash,
        quota_enabled=False,
        quota_policy_key=None,
    )


def test_bootstrap_create_promote_reenable_reset_and_replay(
    repository_factory, repository_rows
) -> None:
    """引导在一行内幂等处理新建、提升、启用、换密与重放。"""
    repository = IdentityRepository(repository_factory)
    created = repository.create_or_promote_admin(_command("new-admin", "new@example.com"))
    assert (created.created, created.user.role, created.user.status) == (
        True,
        Role.ADMIN,
        UserStatus.ENABLED,
    )
    assert repository_rows.scalar(
        "SELECT token_version FROM users WHERE id='new-admin'"
    ) == 0

    _seed_user(repository_rows, "existing", role="USER", status="disabled")
    promoted = repository.create_or_promote_admin(
        _command("unused-id", "existing@example.com", "replacement"), reset_password=True
    )
    assert (promoted.role_changed, promoted.status_changed, promoted.password_reset) == (
        True,
        True,
        True,
    )
    assert repository_rows.rows(
        "SELECT role,status,token_version,password_hash FROM users WHERE id='existing'"
    ) == [("ADMIN", "enabled", 1, "replacement")]

    replayed = repository.create_or_promote_admin(
        _command("other-unused", "existing@example.com", "ignored")
    )
    assert not any(
        (replayed.created, replayed.role_changed, replayed.status_changed, replayed.password_reset)
    )
    assert repository_rows.rows(
        "SELECT token_version,password_hash FROM users WHERE id='existing'"
    ) == [(1, "replacement")]


def test_list_users_filters_and_uses_stable_cursor(repository_factory, repository_rows) -> None:
    """列表按created_at,id稳定续页并拒绝不存在游标。"""
    for index, (role, status) in enumerate(
        [("USER", "enabled"), ("ADMIN", "enabled"), ("USER", "disabled")]
    ):
        repository_rows.insert(
            "users",
            id=f"u{index}",
            normalized_email=f"u{index}@example.com",
            password_hash="hash",
            role=role,
            status=status,
            token_version=0,
            quota_enabled=0,
            created_at=NOW + timedelta(seconds=index),
        )
    repository = IdentityRepository(repository_factory)
    first = repository.list_users(UserListQuery(limit=1))
    second = repository.list_users(UserListQuery(cursor=first.next_cursor, limit=100))
    assert [item.id for item in (*first.items, *second.items)] == ["u0", "u1", "u2"]
    assert len({item.id for item in (*first.items, *second.items)}) == 3
    filtered = repository.list_users(
        UserListQuery(role=Role.USER, status=UserStatus.DISABLED)
    )
    assert [item.id for item in filtered.items] == ["u2"]
    with pytest.raises(DomainError, match="invalid_auth_request"):
        repository.list_users(UserListQuery(cursor="missing"))


def test_role_status_cas_noop_conflict_not_found_and_last_admin_guard(
    repository_factory, repository_rows
) -> None:
    """CAS精确分类且同值0递增、最后可用ADMIN保持0写。"""
    _seed_user(repository_rows, "admin", role="ADMIN")
    _seed_user(repository_rows, "user")
    repository = IdentityRepository(repository_factory)
    changed = repository.set_role("user", Role.USER, UserStatus.ENABLED, Role.ADMIN)
    assert changed.role is Role.ADMIN
    assert repository_rows.scalar("SELECT token_version FROM users WHERE id='user'") == 1
    replayed = repository.set_role("user", Role.ADMIN, UserStatus.ENABLED, Role.ADMIN)
    assert replayed.role is Role.ADMIN
    assert repository_rows.scalar("SELECT token_version FROM users WHERE id='user'") == 1
    with pytest.raises(DomainError, match="revision_conflict"):
        repository.set_status("user", Role.USER, UserStatus.ENABLED, UserStatus.DISABLED)
    with pytest.raises(DomainError, match="not_found"):
        repository.set_status("missing", Role.USER, UserStatus.ENABLED, UserStatus.DISABLED)

    repository.set_role("user", Role.ADMIN, UserStatus.ENABLED, Role.USER)
    with pytest.raises(DomainError, match="permission_denied"):
        repository.set_status("admin", Role.ADMIN, UserStatus.ENABLED, UserStatus.DISABLED)
    assert repository_rows.rows(
        "SELECT status,token_version FROM users WHERE id='admin'"
    ) == [("enabled", 0)]


def test_concurrent_admin_demotion_leaves_one_enabled_admin(
    repository_factory, repository_rows
) -> None:
    """两个独立Session互相降级时最多一项成功且至少一名ADMIN/enabled。"""
    _seed_user(repository_rows, "admin-a", role="ADMIN")
    _seed_user(repository_rows, "admin-b", role="ADMIN")
    barrier = Barrier(2)

    def demote(target: str) -> str:
        barrier.wait()
        try:
            IdentityRepository(repository_factory).set_role(
                target,
                Role.ADMIN,
                UserStatus.ENABLED,
                Role.USER,
            )
        except DomainError as error:
            return error.code
        return "success"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(demote, ("admin-a", "admin-b")))
    assert outcomes.count("success") == 1
    assert outcomes.count("permission_denied") == 1
    assert repository_rows.scalar(
        "SELECT count(*) FROM users WHERE role='ADMIN' AND status='enabled'"
    ) == 1


def test_concurrent_bootstrap_same_email_keeps_one_row(repository_factory, repository_rows) -> None:
    """并发同邮箱引导由数据库唯一键收敛为一行。"""
    barrier = Barrier(2)

    def bootstrap(index: int) -> str:
        barrier.wait()
        result = IdentityRepository(repository_factory).create_or_promote_admin(
            _command(f"admin-{index}", "same@example.com", f"hash-{index}")
        )
        return result.user.id

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(bootstrap, (1, 2)))
    assert ids[0] == ids[1]
    assert repository_rows.scalar(
        "SELECT count(*) FROM users WHERE normalized_email='same@example.com'"
    ) == 1
