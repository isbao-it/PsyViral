"""0003用量幂等作用域迁移的数据与物理契约保真。"""

from __future__ import annotations

from typing import Any

import pytest
from alembic import command
from sqlalchemy import Engine, inspect, text


def _insert_0002_graph(engine: Engine) -> None:
    """写入覆盖USER、GUEST、SYSTEM及model_calls引用的0002数据图。"""
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users "
                "(id,normalized_email,password_hash,role,status,token_version,quota_enabled) "
                "VALUES ('u1','u1@example.invalid','hash','USER','enabled',0,0),"
                "('u2','u2@example.invalid','hash','USER','enabled',0,0)"
            )
        )
        connection.execute(
            text(
                "INSERT INTO guest_devices "
                "(id,fingerprint_hmac,used_count,reserved_count,total_limit,policy_version) "
                "VALUES ('g1','hmac-g1',0,1,7,'v1')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO usage_events "
                "(id,principal_type,user_id,guest_device_id,session_id,request_id,status,"
                "counted_requests,reserved_tokens,input_tokens,output_tokens,estimated_cost,"
                "policy_version) VALUES "
                "('eu','USER','u1',NULL,NULL,'same','RESERVED',0,3,0,0,0.0,'v1'),"
                "('eg','GUEST',NULL,'g1',NULL,'same','RESERVED',0,3,0,0,0.0,'v1'),"
                "('es','SYSTEM',NULL,NULL,NULL,'same','SETTLED',1,0,2,1,0.2,'v1')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO model_calls "
                "(id,task_type,provider,model,prompt_version,input_hash,input_tokens,"
                "output_tokens,cost_estimate,latency_ms,status,usage_event_id,attempt_no) "
                "VALUES ('mc1','EXTRACT','fake','fake','v1','hash',2,1,0.2,1,'SUCCESS','eu',1)"
            )
        )


def _usage_contract(engine: Engine) -> dict[str, Any]:
    """返回除本卡唯一键外必须逐字保留的usage_events物理合同。"""
    inspector = inspect(engine)
    columns = [
        (item["name"], item["nullable"], str(item["default"]))
        for item in inspector.get_columns("usage_events")
    ]
    indexes = {
        item["name"]: item["column_names"]
        for item in inspector.get_indexes("usage_events")
        if not item.get("unique")
    }
    checks = {
        item["name"]: " ".join(item["sqltext"].split())
        for item in inspector.get_check_constraints("usage_events")
    }
    foreign_keys = {
        item["name"]: (
            item["constrained_columns"],
            item["referred_table"],
            item["referred_columns"],
            item["options"].get("ondelete"),
        )
        for item in inspector.get_foreign_keys("usage_events")
    }
    return {
        "columns": columns,
        "pk": inspector.get_pk_constraint("usage_events"),
        "indexes": indexes,
        "checks": checks,
        "foreign_keys": foreign_keys,
    }


def _event_rows(engine: Engine) -> list[tuple[Any, ...]]:
    """返回业务行稳定字段，避免把迁移执行时间混入比较。"""
    with engine.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                text(
                    "SELECT id,principal_type,user_id,guest_device_id,request_id,status,"
                    "counted_requests,reserved_tokens,input_tokens,output_tokens,estimated_cost,"
                    "policy_version FROM usage_events ORDER BY id"
                )
            )
        ]


def test_usage_idempotency_scope_migration_preserves_rows_and_constraints(
    tmp_db: Engine, migration_config: Any
) -> None:
    """0003升降级保真，旧键冲突时降级中止且业务行零删改。"""
    command.upgrade(migration_config, "0002_lexicon_statistics")
    migration_config.attributes["connection"].commit()
    _insert_0002_graph(tmp_db)
    before_contract = _usage_contract(tmp_db)
    before_rows = _event_rows(tmp_db)

    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    assert _usage_contract(tmp_db) == before_contract
    assert _event_rows(tmp_db) == before_rows
    with tmp_db.connect() as connection:
        assert (
            connection.execute(text("SELECT usage_event_id FROM model_calls")).scalar_one() == "eu"
        )
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []

    command.downgrade(migration_config, "0002_lexicon_statistics")
    migration_config.attributes["connection"].commit()
    assert _event_rows(tmp_db) == before_rows
    assert {item["name"] for item in inspect(tmp_db).get_unique_constraints("usage_events")} == {
        "uq_usage_events_principal_type_request_id"
    }
    command.upgrade(migration_config, "0003_usage_event_idempotency_scope")
    migration_config.attributes["connection"].commit()
    assert _event_rows(tmp_db) == before_rows

    with tmp_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO usage_events "
                "(id,principal_type,user_id,guest_device_id,session_id,request_id,status,"
                "counted_requests,reserved_tokens,input_tokens,output_tokens,estimated_cost,"
                "policy_version) VALUES "
                "('eu2','USER','u2',NULL,NULL,'same','RESERVED',0,0,0,0,0.0,'v1')"
            )
        )
    conflict_rows = _event_rows(tmp_db)
    with pytest.raises(Exception, match="CARD03_DOWNGRADE_IDEMPOTENCY_CONFLICT"):
        command.downgrade(migration_config, "0002_lexicon_statistics")
    migration_config.attributes["connection"].rollback()
    assert _event_rows(tmp_db) == conflict_rows
    with tmp_db.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
