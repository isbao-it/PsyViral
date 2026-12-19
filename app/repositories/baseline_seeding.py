"""正式基线参数化SQL：调用方持有事务，模块不提交、不回滚、不装配运行时。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from app.domain.entities import DomainError

SYSTEM_ACTOR_ID = "system-case-ingestion-v1"
_ACTOR = {
    "id": SYSTEM_ACTOR_ID,
    "normalized_email": "system-case-ingestion-v1@system.invalid",
    "password_hash": "!system-case-ingestion-no-login!",
    "role": "USER",
    "status": "disabled",
    "token_version": 0,
    "quota_enabled": False,
    "quota_policy_key": None,
}
_TABLE_KEYS = ("users", "content_categories", "psych_terms")


def _execute(connection: Connection | sqlite3.Connection, sql: str, values: dict[str, Any]) -> Any:
    """只适配本文件的参数化SQL；不改变连接的事务状态。"""
    if isinstance(connection, sqlite3.Connection):
        return connection.execute(sql, values)
    return connection.execute(text(sql), values)


def _rows(
    connection: Connection | sqlite3.Connection, sql: str, values: dict[str, Any]
) -> list[dict[str, Any]]:
    """将两种连接的查询行映射为相同形状，保留原字段值。"""
    cursor = _execute(connection, sql, values)
    if isinstance(connection, sqlite3.Connection):
        keys = [item[0] for item in cursor.description]
        return [dict(zip(keys, row, strict=True)) for row in cursor.fetchall()]
    return [dict(row) for row in cursor.mappings().all()]


def _identity(connection: Connection | sqlite3.Connection) -> bool:
    """核对ID和邮箱的唯一归属及全部固定字段，已有创建时间只读保留。"""
    rows = _rows(
        connection, "SELECT * FROM users WHERE id=:id OR normalized_email=:normalized_email", _ACTOR
    )
    if not rows:
        return False
    if len(rows) != 1 or any(rows[0][key] != value for key, value in _ACTOR.items()):
        raise DomainError("immutable_history")
    return True


def ensure_system_actor(
    connection: Connection | sqlite3.Connection, *, created_at: datetime
) -> str:
    """按需建立受控系统人并返回其 id；只发 SQL，不 commit/rollback，
    不 import devtools/services/adapters。

    Args:
        connection: 调用方已开启事务的连接，写入随调用方事务提交或回滚。
        created_at: 首次创建使用的可信UTC时刻；重放保留原创建时间。

    Returns:
        不可登录、不可审批的固定系统人ID。
    """
    if _identity(connection):
        return SYSTEM_ACTOR_ID
    values = {**_ACTOR, "created_at": _utc(created_at).isoformat()}
    try:
        _execute(
            connection,
            "INSERT INTO users(id,normalized_email,password_hash,role,status,token_version,"
            "quota_enabled,quota_policy_key,created_at) "
            "VALUES(:id,:normalized_email,:password_hash,"
            ":role,:status,:token_version,:quota_enabled,:quota_policy_key,:created_at)",
            values,
        )
    except (sqlite3.IntegrityError, IntegrityError) as error:
        # 只处理本次users身份唯一键竞争；触发器/CHECK/FK等驱动故障必须原样上抛。
        original = error.orig if isinstance(error, IntegrityError) else error
        if getattr(original, "sqlite_errorcode", None) not in (
            sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY,
            sqlite3.SQLITE_CONSTRAINT_UNIQUE,
        ) or str(original) not in (
            "UNIQUE constraint failed: users.id",
            "UNIQUE constraint failed: users.normalized_email",
        ):
            raise
        if not _identity(connection):
            raise
    return SYSTEM_ACTOR_ID


def _keys(value: object, keys: set[str]) -> dict[str, Any]:
    """清单对象拒绝缺失或未知字段，不推测默认值。"""
    if not isinstance(value, dict) or set(value) != keys:
        raise DomainError("invalid_config_value")
    return value


def _string(value: object) -> str:
    """保留人工原值，拒绝空白、非字符串与开发桩身份/标记。"""
    if (
        not isinstance(value, str)
        or not value.strip()
        or value.startswith("dev-stub-")
        or "DEV_STUB_ONLY" in value
    ):
        raise DomainError("invalid_config_value")
    return value


def _utc(value: object) -> datetime:
    """仅显式校验可信时刻和批准时刻的格式，未知调用异常不在此捕获。"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            raise DomainError("invalid_config_value") from None
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise DomainError("invalid_config_value")
    return value.astimezone(UTC)


def _stored_time(value: object) -> datetime | None:
    """兼容SQLite/SQLAlchemy既有UTC存储形式，仅用于读取历史值比较。"""
    if not isinstance(value, (str, datetime)):
        return None
    try:
        result = datetime.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def _validate(
    manifest: dict[str, object], now: datetime
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """校验外部批准清单的严格字段/类型/唯一性/指纹，返回已校验数组及审批。"""
    _keys(manifest, {"version", "approval", "categories", "terms"})
    if manifest["version"] != "baseline-v1":
        raise DomainError("invalid_config_value")
    approval = _keys(manifest["approval"], {"approved_by", "approved_at", "content_sha256"})
    for value in approval.values():
        _string(value)
    if _utc(approval["approved_at"]) > _utc(now):
        raise DomainError("invalid_config_value")
    arrays: list[list[dict[str, Any]]] = []
    for name, keys, unique in (
        ("categories", {"id", "name", "definition", "active"}, ("id", "name")),
        (
            "terms",
            {
                "id",
                "canonical_name",
                "normalized_name",
                "definition",
                "status",
                "source",
                "cluster_id",
            },
            ("id", "canonical_name", "normalized_name"),
        ),
    ):
        items = manifest[name]
        if not isinstance(items, list) or not items:
            raise DomainError("invalid_config_value")
        seen: dict[str, set[str]] = {key: set() for key in unique}
        for raw in items:
            item = _keys(raw, keys)
            for key in keys - {"active", "cluster_id"}:
                _string(item[key])
            if name == "categories":
                if item["active"] is not True:
                    raise DomainError("invalid_config_value")
            elif (
                item["status"] != "ACTIVE"
                or item["source"] != "SEED"
                or item["cluster_id"] is not None
            ):
                raise DomainError("invalid_config_value")
            for key in unique:
                if item[key] in seen[key]:
                    raise DomainError("invalid_config_value")
                seen[key].add(item[key])
        arrays.append(items)
    # 指纹只覆盖内容三键且保留数组顺序，审批字段不参与，避免循环指纹。
    content = {key: manifest[key] for key in ("version", "categories", "terms")}
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    if digest != approval["content_sha256"]:
        raise DomainError("invalid_config_value")
    return arrays[0], arrays[1], approval


def seed_baseline(
    connection: Connection | sqlite3.Connection,
    manifest: dict[str, object],
    *,
    apply: bool,
    now: datetime,
) -> dict[str, object]:
    """校验人工批准清单，预览或按清单原子播种三表；事务由调用方管理。

    Args:
        connection: 预览只读连接，或调用方已经开启的写事务连接。
        manifest: 含明确人工批准身份/时间/内容指纹的清单，不提供默认条目。
        apply: 仅True允许写入系统人、类目和正式心理词。
        now: 可信UTC运行钟，仅首次新增使用，不重写旧行。

    Returns:
        已核验内容指纹及三表实际新增/精确已存在数量。
    """
    # 数据入口：维护CLI或21g传入已有事务及外部清单，不从环境或上层取配置。
    categories, terms, approval = _validate(manifest, now)
    approver = approval["approved_by"]
    if approver == SYSTEM_ACTOR_ID:
        raise DomainError("permission_denied")
    users = _rows(connection, "SELECT role,status FROM users WHERE id=:id", {"id": approver})
    if not users:
        raise DomainError("not_found")
    if users[0] != {"role": "ADMIN", "status": "enabled"}:
        raise DomainError("permission_denied")
    existing = dict.fromkeys(_TABLE_KEYS, 0)
    inserted = dict.fromkeys(_TABLE_KEYS, 0)
    existing["users"] = int(_identity(connection))
    pending: dict[str, list[dict[str, Any]]] = {"content_categories": [], "psych_terms": []}
    # 先核对全部历史再发任何INSERT，避免调用方捕获领域错误后误提交半批数据。
    for table, items, natural in (
        ("content_categories", categories, "name"),
        ("psych_terms", terms, "normalized_name"),
    ):
        for item in items:
            values = dict(item)
            if table == "psych_terms":
                values.update(approved_by=approver, approved_at=approval["approved_at"])
            rows = _rows(
                connection, f"SELECT * FROM {table} WHERE id=:id OR {natural}=:{natural}", values
            )
            if not rows:
                pending[table].append(values)
                continue
            if len(rows) != 1 or any(
                (
                    _stored_time(rows[0][key]) != _utc(value)
                    if key == "approved_at"
                    else rows[0][key] != value
                )
                for key, value in values.items()
            ):
                raise DomainError("immutable_history")
            existing[table] += 1
    if apply:
        ensure_system_actor(connection, created_at=now)
        inserted["users"] = 1 - existing["users"]
        for table, items in pending.items():
            for values in items:
                if table == "psych_terms":
                    values = {**values, "created_at": _utc(now).isoformat()}
                keys = tuple(values)
                _execute(
                    connection,
                    f"INSERT INTO {table} ({','.join(keys)}) "
                    f"VALUES ({','.join(':' + key for key in keys)})",
                    values,
                )
                inserted[table] += 1
    # 数据出口只含数量/指纹，不泄露清单正文、密码标记或审核人的其它字段。
    return {"manifest_hash": approval["content_sha256"], "inserted": inserted, "existing": existing}
