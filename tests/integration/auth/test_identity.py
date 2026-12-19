"""GWT-02～04：注册、Argon2id与登录。"""

from __future__ import annotations

import importlib.metadata
import secrets
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from argon2 import extract_parameters
from sqlalchemy import Engine, text

from app.adapters.auth import Argon2PasswordHasher, HmacGuestCredentialAdapter, JoseJwtAdapter
from app.domain.entities import DomainError
from app.repositories.identity import IdentityRepository
from app.services.auth import AuthService


def _table_snapshot(engine: Engine) -> dict[str, list[tuple[object, ...]]]:
    """从独立连接读取身份与计量四表的完整业务行。"""
    with engine.connect() as connection:
        return {
            table: [tuple(row) for row in connection.execute(text(f"SELECT * FROM {table}"))]
            for table in ("users", "guest_devices", "usage_events", "usage_daily")
        }


class _BarrierRepository:
    """只在真实create_user调用前对齐两线程，不替代数据库行为。"""

    def __init__(self, delegate: IdentityRepository, barrier: Barrier) -> None:
        """保存真实仓储和一次性线程屏障。"""
        self._delegate = delegate
        self._barrier = barrier

    def create_user(self, command):  # type: ignore[no-untyped-def]
        """同时进入真实SQLite唯一键竞争。"""
        self._barrier.wait(timeout=30)
        return self._delegate.create_user(command)

    def __getattr__(self, name: str):
        """其余身份能力原样委托给真实仓储。"""
        return getattr(self._delegate, name)


def _service_with_repository(
    repository: object,
    auth_settings,
    auth_clock: Any,
) -> AuthService:
    """为并发节点复用真实适配器并替换同步包装仓储。"""
    return AuthService(
        repository=repository,
        password_hasher=Argon2PasswordHasher(),
        jwt_port=JoseJwtAdapter(auth_settings),
        guest_credential_port=HmacGuestCredentialAdapter(auth_settings),
        clock=auth_clock,
        settings=auth_settings,
    )


def test_registration_normalizes_email_and_races_atomically(
    auth_db: Engine,
    identity_repository: IdentityRepository,
    auth_settings,
    auth_clock: Any,
    password: str,
) -> None:
    """ASCII邮箱边界和同规范邮箱竞态必须由真唯一键给出一成一败。"""
    invalid = ["", " \t\r\n", "plain-address", "@domain", "local@", "a@@b", "用户@example.com"]
    service = _service_with_repository(identity_repository, auth_settings, auth_clock)
    baseline = _table_snapshot(auth_db)
    for email in invalid:
        with pytest.raises(DomainError) as exc_info:
            service.register(email, password)
        assert exc_info.value.code == "invalid_email"
    too_long = f"{'a' * 250}@x.test"
    with pytest.raises(DomainError) as exc_info:
        service.register(too_long, password)
    assert exc_info.value.code == "invalid_email"
    assert _table_snapshot(auth_db) == baseline

    preserved = service.register(" First.Last+Tag@Example.com ", password)
    assert preserved.normalized_email == "first.last+tag@example.com"

    barrier = Barrier(2)
    racing_service = _service_with_repository(
        _BarrierRepository(identity_repository, barrier), auth_settings, auth_clock
    )

    def register(candidate: str) -> str:
        try:
            result = racing_service.register(candidate, password)
            return f"success:{result.id}"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(register, (" Creator@Example.com ", "creator@example.com")))
    assert sum(result.startswith("success:") for result in results) == 1
    assert results.count("email_already_registered") == 1
    with auth_db.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT normalized_email, role, status, token_version, quota_enabled, "
                "quota_policy_key, password_hash FROM users "
                "WHERE normalized_email='creator@example.com'"
            )
        ).all()
    assert len(rows) == 1
    assert rows[0][:6] == ("creator@example.com", "USER", "enabled", 0, 0, None)
    assert rows[0].password_hash != password


def test_passwords_use_real_salted_argon2id(
    auth_db: Engine,
    auth_service: AuthService,
    password: str,
) -> None:
    """真实argon2-cffi必须固定Argon2id强度、随机盐且不接受其他格式。"""
    auth_service.register("one@example.com", password)
    auth_service.register("two@example.com", password)
    with auth_db.connect() as connection:
        hashes = list(
            connection.execute(
                text("SELECT password_hash FROM users ORDER BY normalized_email")
            ).scalars()
        )
    assert importlib.metadata.version("argon2-cffi") == "25.1.0"
    assert len(hashes) == 2
    assert hashes[0] != hashes[1]
    assert all(value.startswith("$argon2id$") for value in hashes)
    for value in hashes:
        parameters = extract_parameters(value)
        assert parameters.memory_cost == 65536
        assert parameters.time_cost == 3
        assert parameters.parallelism == 4
        assert parameters.hash_len == 32
        assert parameters.salt_len == 16
        assert password not in value

    hasher = Argon2PasswordHasher()
    assert hasher.verify(password, hashes[0]) is True
    assert hasher.verify(secrets.token_urlsafe(24), hashes[0]) is False
    assert hasher.verify(password, "$2b$12$not-an-argon2-hash") is False
    assert hasher.verify(password, "pbkdf2:sha256:not-argon2") is False
    assert hasher.verify(password, "scrypt:not-argon2") is False


def test_login_success_and_uniform_invalid_credentials(
    auth_db: Engine,
    auth_service: AuthService,
    password: str,
) -> None:
    """登录成功返回脱敏身份和JWT，三类失败统一且不写业务表。"""
    registered = auth_service.register(" Login@Example.com ", password)
    identity, token = auth_service.login("login@example.com", password)
    assert identity == registered
    assert set(identity.model_dump()) == {"id", "normalized_email", "role"}
    assert auth_service.authenticate_user(token) == identity

    baseline = _table_snapshot(auth_db)
    for email, candidate in (
        ("login@example.com", secrets.token_urlsafe(24)),
        ("missing@example.com", password),
    ):
        with pytest.raises(DomainError) as exc_info:
            auth_service.login(email, candidate)
        assert exc_info.value.code == "invalid_credentials"
    assert _table_snapshot(auth_db) == baseline

    with auth_db.begin() as connection:
        connection.execute(
            text("UPDATE users SET status='disabled' WHERE id=:user_id"),
            {"user_id": registered.id},
        )
    disabled_baseline = _table_snapshot(auth_db)
    with pytest.raises(DomainError) as exc_info:
        auth_service.login("login@example.com", password)
    assert exc_info.value.code == "invalid_credentials"
    assert _table_snapshot(auth_db) == disabled_baseline
    assert password not in repr(identity)
    assert token not in repr(identity)
