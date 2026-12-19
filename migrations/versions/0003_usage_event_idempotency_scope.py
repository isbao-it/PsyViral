"""把用量幂等键从主体类型收窄为真实主体作用域。"""

from __future__ import annotations

import sqlite3
from typing import Any

from alembic import context, op

revision: str = "0003_usage_event_idempotency_scope"
down_revision: str = "0002_lexicon_statistics"
branch_labels: str | None = None
depends_on: str | None = None

_COLUMNS = (
    "id",
    "principal_type",
    "user_id",
    "guest_device_id",
    "session_id",
    "request_id",
    "status",
    "counted_requests",
    "reserved_tokens",
    "input_tokens",
    "output_tokens",
    "estimated_cost",
    "policy_version",
    "created_at",
)


def _raw_connection() -> sqlite3.Connection:
    """取得在线SQLite原生连接，供事务外切换外键开关。"""
    if context.is_offline_mode():
        raise RuntimeError("0003 requires online migration")
    connection = op.get_bind()
    if connection.dialect.name != "sqlite":
        raise RuntimeError("0003 requires SQLite")
    return connection.connection.driver_connection


def _verify_foreign_keys(raw: sqlite3.Connection) -> None:
    """确认外键已恢复且全库没有悬空引用。"""
    if raw.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("0003 requires foreign_keys=1")
    violations = raw.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise RuntimeError(f"CARD03_FOREIGN_KEY_CHECK {violations}")


def _create_usage_table(raw: sqlite3.Connection, *, legacy_unique: bool) -> None:
    """创建逐列冻结的usage_events临时表，可选择恢复旧唯一键。"""
    legacy = (
        ", CONSTRAINT uq_usage_events_principal_type_request_id UNIQUE (principal_type, request_id)"
        if legacy_unique
        else ""
    )
    # SQLAlchemy的SQLite反射器按逗号分隔的DDL片段恢复命名FK；保持约束在
    # 单个片段内，才能让迁移审计继续看到原来的名称和ON DELETE语义。
    raw.execute(
        "CREATE TABLE usage_events_card03_tmp ("
        "id TEXT NOT NULL, "
        "principal_type TEXT NOT NULL, "
        "user_id TEXT, "
        "guest_device_id TEXT, "
        "session_id TEXT, "
        "request_id TEXT NOT NULL, "
        "status TEXT NOT NULL, "
        "counted_requests INTEGER NOT NULL, "
        "reserved_tokens INTEGER NOT NULL, "
        "input_tokens INTEGER NOT NULL, "
        "output_tokens INTEGER NOT NULL, "
        "estimated_cost FLOAT NOT NULL, "
        "policy_version TEXT NOT NULL, "
        "created_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) NOT NULL, "
        "CONSTRAINT pk_usage_events PRIMARY KEY (id), "
        "CONSTRAINT ck_usage_events_principal_type_values "
        "CHECK (principal_type IN ('USER','GUEST','SYSTEM')), "
        "CONSTRAINT ck_usage_events_status_values "
        "CHECK (status IN ('RESERVED','SETTLED','RELEASED')), "
        "CONSTRAINT ck_usage_events_principal_matches_type CHECK ("
        "(principal_type = 'USER' AND user_id IS NOT NULL AND guest_device_id IS NULL) OR "
        "(principal_type = 'GUEST' AND user_id IS NULL AND guest_device_id IS NOT NULL) OR "
        "(principal_type = 'SYSTEM' AND user_id IS NULL AND guest_device_id IS NULL)), "
        "CONSTRAINT fk_usage_events_user_id_users FOREIGN KEY(user_id) "
        "REFERENCES users (id) ON DELETE RESTRICT, "
        "CONSTRAINT fk_usage_events_guest_device_id_guest_devices FOREIGN KEY(guest_device_id) "
        "REFERENCES guest_devices (id) ON DELETE RESTRICT, "
        "CONSTRAINT fk_usage_events_session_id_chat_sessions FOREIGN KEY(session_id) "
        "REFERENCES chat_sessions (id) ON DELETE RESTRICT" + legacy + ")"
    )


def _create_indexes(raw: sqlite3.Connection, *, legacy_unique: bool) -> None:
    """恢复两个普通索引，并按目标版本创建唯一对象。"""
    raw.execute(
        "CREATE INDEX ix_usage_events_user_id_created_at ON usage_events (user_id, created_at)"
    )
    raw.execute(
        "CREATE INDEX ix_usage_events_guest_device_id_created_at "
        "ON usage_events (guest_device_id, created_at)"
    )
    if legacy_unique:
        return
    raw.execute(
        "CREATE UNIQUE INDEX uq_usage_events_user_id_request_id "
        "ON usage_events (user_id, request_id) WHERE principal_type = 'USER'"
    )
    raw.execute(
        "CREATE UNIQUE INDEX uq_usage_events_guest_device_id_request_id "
        "ON usage_events (guest_device_id, request_id) WHERE principal_type = 'GUEST'"
    )
    raw.execute(
        "CREATE UNIQUE INDEX uq_usage_events_request_id "
        "ON usage_events (request_id) WHERE principal_type = 'SYSTEM'"
    )


def _rebuild(raw: sqlite3.Connection, *, legacy_unique: bool) -> None:
    """在受控事务中重建表，失败时恢复原表和全部业务行。"""
    before_ids = [row[0] for row in raw.execute("SELECT id FROM usage_events ORDER BY id")]
    # 为什么：model_calls真实引用usage_events，SQLite重建父表必须在事务外关闭
    # 外键；重建事务提交后立即恢复并做全库检查，不能把关闭外键当成跳过验证。
    raw.commit()
    raw.execute("PRAGMA foreign_keys=OFF")
    if raw.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
        raise RuntimeError("0003 could not disable foreign_keys")
    try:
        raw.execute("BEGIN IMMEDIATE")
        _create_usage_table(raw, legacy_unique=legacy_unique)
        columns = ", ".join(_COLUMNS)
        raw.execute(
            f"INSERT INTO usage_events_card03_tmp ({columns}) SELECT {columns} FROM usage_events"
        )
        copied_ids = [
            row[0] for row in raw.execute("SELECT id FROM usage_events_card03_tmp ORDER BY id")
        ]
        if copied_ids != before_ids:
            raise RuntimeError("CARD03_USAGE_ROWS_CHANGED")
        raw.execute("DROP TABLE usage_events")
        raw.execute("ALTER TABLE usage_events_card03_tmp RENAME TO usage_events")
        _create_indexes(raw, legacy_unique=legacy_unique)
        raw.commit()
    except BaseException:
        raw.rollback()
        raise
    finally:
        raw.execute("PRAGMA foreign_keys=ON")
    _verify_foreign_keys(raw)


def upgrade() -> None:
    """保真移除旧唯一键并创建USER、GUEST、SYSTEM三条部分唯一索引。"""
    raw = _raw_connection()
    _verify_foreign_keys(raw)
    _rebuild(raw, legacy_unique=False)


def downgrade() -> None:
    """无旧键冲突时恢复0002唯一键，否则在任何业务写入前中止。"""
    raw = _raw_connection()
    _verify_foreign_keys(raw)
    conflicts: list[tuple[Any, ...]] = raw.execute(
        "SELECT principal_type, request_id, count(*) FROM usage_events "
        "GROUP BY principal_type, request_id HAVING count(*) > 1 "
        "ORDER BY principal_type, request_id"
    ).fetchall()
    if conflicts:
        raise RuntimeError(f"CARD03_DOWNGRADE_IDEMPOTENCY_CONFLICT {conflicts}")
    _rebuild(raw, legacy_unique=True)
