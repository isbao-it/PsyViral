"""卡04a身份集成测试的0003真库与安全运行时夹具。"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.auth import Argon2PasswordHasher, HmacGuestCredentialAdapter, JoseJwtAdapter
from app.core.config import Settings
from app.db.session import create_session_factory
from app.repositories.identity import IdentityRepository
from app.services.auth import AuthService

T0 = datetime(2026, 9, 16, tzinfo=UTC)


class MutableClock:
    """让测试显式推进UTC时间，避免读取机器时钟。"""

    def __init__(self, now: datetime = T0) -> None:
        """保存初始UTC时间。"""
        self.current = now

    def now(self) -> datetime:
        """返回测试当前显式时间。"""
        return self.current


@pytest.fixture
def auth_db(tmp_db: Engine, migration_config: Any) -> Engine:
    """连续迁移到0003并返回卡04a独占的真实SQLite文件库。"""
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    return tmp_db


@pytest.fixture
def auth_factory(auth_db: Engine) -> sessionmaker[Session]:
    """返回每次调用创建独立Session的工厂。"""
    return create_session_factory(auth_db)


@pytest.fixture
def auth_settings() -> Settings:
    """用运行时随机密钥构造有效04a配置，源码不保存秘密。"""
    return Settings(
        _env_file=None,
        jwt_secret=secrets.token_urlsafe(48),
        guest_device_hmac_secret=secrets.token_urlsafe(48),
        jwt_access_ttl_seconds=60,
    )


@pytest.fixture
def auth_clock() -> MutableClock:
    """返回可由单个主用例显式推进的UTC时钟。"""
    return MutableClock()


@pytest.fixture
def password() -> str:
    """返回只存在于当前测试进程内的随机密码。"""
    return secrets.token_urlsafe(24)


@pytest.fixture
def identity_repository(auth_factory: sessionmaker[Session]) -> IdentityRepository:
    """返回绑定0003真库的身份仓储。"""
    return IdentityRepository(auth_factory)


@pytest.fixture
def auth_service(
    identity_repository: IdentityRepository,
    auth_settings: Settings,
    auth_clock: MutableClock,
) -> AuthService:
    """组装真实Argon2、JWT、HMAC与身份仓储服务。"""
    return AuthService(
        repository=identity_repository,
        password_hasher=Argon2PasswordHasher(),
        jwt_port=JoseJwtAdapter(auth_settings),
        guest_credential_port=HmacGuestCredentialAdapter(auth_settings),
        clock=auth_clock,
        settings=auth_settings,
    )
