"""卡03仓储集成测试的0003真库、固定时钟与显式行构造器。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import create_session_factory

NOW = datetime(2026, 9, 15, 12, tzinfo=UTC)


class FixedClock:
    """为仓储写路径返回固定UTC时间。"""

    def now(self) -> datetime:
        """返回不会随测试运行时刻漂移的UTC时间。"""
        return NOW


class RepositoryRows:
    """只为测试向已迁移SQLite写入显式物理行。"""

    def __init__(self, engine: Engine) -> None:
        """保存当前测试独占的临时引擎。"""
        self.engine = engine

    def insert(self, table: str, **values: Any) -> None:
        """用独立短事务插入一行测试数据。"""
        # text()不会调用ORM的UTCDateTime转换器；显式转ISO文本以匹配真实模型写入格式。
        values = {
            column: value.isoformat() if isinstance(value, datetime) else value
            for column, value in values.items()
        }
        columns = ", ".join(values)
        bindings = ", ".join(f":{column}" for column in values)
        with self.engine.begin() as connection:
            connection.execute(
                text(f"INSERT INTO {table} ({columns}) VALUES ({bindings})"),
                values,
            )

    def count(self, table: str) -> int:
        """从独立连接读取指定测试表的行数。"""
        with self.engine.connect() as connection:
            return connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()

    def scalar(self, sql: str, **parameters: Any) -> Any:
        """从独立连接执行只读标量SQL。"""
        with self.engine.connect() as connection:
            return connection.execute(text(sql), parameters).scalar_one()

    def rows(self, sql: str, **parameters: Any) -> list[tuple[Any, ...]]:
        """从独立连接返回只读SQL的全部元组。"""
        with self.engine.connect() as connection:
            return [tuple(row) for row in connection.execute(text(sql), parameters)]

    def user(self, user_id: str) -> None:
        """插入一个可被所有权或审计外键引用的用户。"""
        self.insert(
            "users",
            id=user_id,
            normalized_email=f"{user_id}@example.invalid",
            password_hash="test-hash",
            role="USER",
            status="enabled",
            token_version=0,
            quota_enabled=0,
        )

    def guest(self, guest_id: str) -> None:
        """插入一个可拥有会话的游客设备。"""
        self.insert(
            "guest_devices",
            id=guest_id,
            fingerprint_hmac=f"hmac-{guest_id}",
            used_count=0,
            reserved_count=0,
            total_limit=5,
            policy_version="test-v1",
        )


@pytest.fixture
def repository_db(tmp_db: Engine, migration_config: Any) -> Engine:
    """连续安装到显式0003版本，禁止随未来head漂移。"""
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    return tmp_db


@pytest.fixture
def repository_factory(repository_db: Engine) -> sessionmaker[Session]:
    """返回每次调用都创建独立Session的工厂。"""
    return create_session_factory(repository_db)


@pytest.fixture
def repository_rows(repository_db: Engine) -> RepositoryRows:
    """返回绑定当前临时库的显式行构造器。"""
    return RepositoryRows(repository_db)


@pytest.fixture
def fixed_clock() -> FixedClock:
    """返回卡03a时间敏感路径共用的固定时钟。"""
    return FixedClock()
