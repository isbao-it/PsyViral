"""卡02b在线迁移、三表保真与跨卡FK验证。"""

from __future__ import annotations

from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.integration.db.test_lexicon_stats_helpers import (
    A1,
    CAT1,
    SESSION1,
    STATS2,
    TERM2,
    V1,
    LexiconRows,
    statistics_set,
    uid,
)

CHILDREN = ("case_term_labels", "scoring_runs", "scoring_items")


def _tables(engine: Engine) -> set[str]:
    """返回排除Alembic版本表的业务表集合。"""
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def _fk_map(engine: Engine, table: str) -> dict[str, list[Any]]:
    """返回真SQLite反射的命名FK结构。"""
    return {
        item["name"]: [
            item["constrained_columns"],
            item["referred_table"],
            item["referred_columns"],
            item["options"].get("ondelete"),
        ]
        for item in inspect(engine).get_foreign_keys(table)
    }


def _definition(engine: Engine, table: str) -> dict[str, Any]:
    """反射三张重建表的全部列与命名对象。"""
    inspector = inspect(engine)
    pk = inspector.get_pk_constraint(table)
    return {
        "columns": [
            (item["name"], str(item["type"]), item["nullable"], item["default"])
            for item in inspector.get_columns(table)
        ],
        "pk": (pk["name"], pk["constrained_columns"]),
        "unique": {
            item["name"]: item["column_names"] for item in inspector.get_unique_constraints(table)
        },
        "indexes": {item["name"]: item["column_names"] for item in inspector.get_indexes(table)},
        "checks": {
            item["name"]: item["sqltext"] for item in inspector.get_check_constraints(table)
        },
        "foreign_keys": _fk_map(engine, table),
    }


def _cross_rows(rows: LexiconRows, term_id: str = TERM2, stats_id: str = STATS2) -> None:
    """写三张子表各一行，父ID由调用方明确指定。"""
    rows.insert(
        "case_term_labels",
        {
            "case_id": V1,
            "term_id": term_id,
            "analysis_id": A1,
            "confidence": 0.8,
            "evidence_json": "{}",
            "source": "test",
        },
    )
    rows.insert(
        "scoring_runs",
        {
            "id": uid(200),
            "session_id": SESSION1,
            "input_hash": "score",
            "category_id": CAT1,
            "config_version": "v1",
            "statistics_set_id": stats_id,
        },
    )
    rows.insert(
        "scoring_items",
        {
            "run_id": uid(200),
            "term_id": term_id,
            "category_score": 1.0,
            "heat_score": 1.0,
            "relevance_score": 1.0,
            "total_score": 1.0,
            "rank": 1,
            "explanation_json": "{}",
        },
    )


def test_0002_adds_exact_cross_card_foreign_keys(
    lexicon_stats_db: Engine, lexicon_contract: dict
) -> None:
    """升级后3个跨卡FK的名称、列序、目标和RESTRICT精确。"""
    assert _tables(lexicon_stats_db) == set(lexicon_contract["final_tables"])
    for table, item in lexicon_contract["cross_card"].items():
        assert _fk_map(lexicon_stats_db, table)[item["physical"]] == [
            item["columns"],
            item["parent"],
            item["remote_columns"],
            item["ondelete"],
        ]


def test_0002_batch_preserves_all_three_child_definitions(
    tmp_db: Engine, migration_config: Any, lexicon_contract: dict
) -> None:
    """三表重建前后仅各增加指定一条FK，其余结构逐项保真。"""
    command.upgrade(migration_config, "0001_init")
    migration_config.attributes["connection"].commit()
    before = {table: _definition(tmp_db, table) for table in CHILDREN}
    command.upgrade(migration_config, "0002_lexicon_statistics")
    migration_config.attributes["connection"].commit()
    after = {table: _definition(tmp_db, table) for table in CHILDREN}
    for table in CHILDREN:
        expected_fk = lexicon_contract["cross_card"][table]
        actual = after[table].copy()
        new_fks = actual.pop("foreign_keys")
        old = before[table].copy()
        old_fks = old.pop("foreign_keys")
        assert actual == old
        assert new_fks == old_fks | {
            expected_fk["physical"]: [
                expected_fk["columns"],
                expected_fk["parent"],
                expected_fk["remote_columns"],
                "RESTRICT",
            ]
        }


def test_cross_card_missing_parent_rejected_and_valid_parent_writable(
    lexicon_rows: LexiconRows,
) -> None:
    """三子表拒绝不存在父ID，真实父图齐备后各可写一行。"""
    lexicon_rows.seed_base()
    missing = uid(999)
    lexicon_rows.reject(
        "case_term_labels",
        {
            "case_id": V1,
            "term_id": missing,
            "analysis_id": A1,
            "confidence": 0.8,
            "evidence_json": "{}",
            "source": "test",
        },
    )
    lexicon_rows.reject(
        "scoring_runs",
        {
            "id": uid(201),
            "session_id": SESSION1,
            "input_hash": "score",
            "category_id": CAT1,
            "config_version": "v1",
            "statistics_set_id": missing,
        },
    )
    lexicon_rows.reject(
        "scoring_items",
        {
            "run_id": missing,
            "term_id": missing,
            "category_score": 1.0,
            "heat_score": 1.0,
            "relevance_score": 1.0,
            "total_score": 1.0,
            "rank": 1,
            "explanation_json": "{}",
        },
    )
    lexicon_rows.seed_lexicon()
    _cross_rows(lexicon_rows)
    assert {table: lexicon_rows.count(table) for table in CHILDREN} == dict.fromkeys(CHILDREN, 1)


def test_cross_card_parent_delete_restricted(lexicon_rows: LexiconRows) -> None:
    """仅被跨卡子表引用的正式词和统计集合不可硬删除。"""
    lexicon_rows.seed_base()
    lexicon_rows.seed_lexicon()
    stats3 = uid(132)
    lexicon_rows.insert(
        "statistics_sets", statistics_set(id=stats3, stats_revision=3, manifest_hash="manifest-3")
    )
    _cross_rows(lexicon_rows, term_id=TERM2, stats_id=stats3)
    for table, identifier in (("psych_terms", TERM2), ("statistics_sets", stats3)):
        with pytest.raises(IntegrityError):
            with lexicon_rows.engine.begin() as connection:
                connection.execute(text(f"DELETE FROM {table} WHERE id=:id"), {"id": identifier})
    assert lexicon_rows.count("psych_terms") == 2
    assert lexicon_rows.count("statistics_sets") == 3
    assert {table: lexicon_rows.count(table) for table in CHILDREN} == dict.fromkeys(CHILDREN, 1)


@pytest.mark.parametrize(
    "vector", [(1, 0, 0), (0, 1, 0), (0, 1, 1)], ids=["labels-only", "run-only", "run-and-item"]
)
def test_0002_aborts_nonempty_children_without_data_loss(
    vector: tuple[int, int, int], tmp_db: Engine, migration_config: Any, db_contract: dict
) -> None:
    """三种可成立非空向量均原样中止，完整数据和0001版本不前移。"""
    command.upgrade(migration_config, "0001_init")
    migration_config.attributes["connection"].commit()
    rows = LexiconRows(tmp_db)
    rows.seed_base()
    if vector[0]:
        rows.insert(
            "case_term_labels",
            {
                "case_id": V1,
                "term_id": uid(900),
                "analysis_id": A1,
                "confidence": 0.8,
                "evidence_json": "{}",
                "source": "test",
            },
        )
    if vector[1]:
        rows.insert(
            "scoring_runs",
            {
                "id": uid(200),
                "session_id": SESSION1,
                "input_hash": "score",
                "category_id": CAT1,
                "config_version": "v1",
                "statistics_set_id": uid(901),
            },
        )
    if vector[2]:
        rows.insert(
            "scoring_items",
            {
                "run_id": uid(200),
                "term_id": uid(902),
                "category_score": 1.0,
                "heat_score": 1.0,
                "relevance_score": 1.0,
                "total_score": 1.0,
                "rank": 1,
                "explanation_json": "{}",
            },
        )
    before = {table: rows.rows(table) for table in CHILDREN}
    with pytest.raises(RuntimeError, match="CARD02B_NONEMPTY_CHILDREN") as caught:
        command.upgrade(migration_config, "0002_lexicon_statistics")
    migration_config.attributes["connection"].rollback()
    assert all(
        f"{table}={count}" in str(caught.value)
        for table, count in zip(CHILDREN, vector, strict=True)
    )
    assert {table: rows.rows(table) for table in CHILDREN} == before
    assert _tables(tmp_db) == set(db_contract["tables"])
    with tmp_db.connect() as connection:
        assert (
            connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            == "0001_init"
        )


def test_0002_schema_upgrade_downgrade_upgrade(
    tmp_db: Engine, migration_config: Any, db_contract: dict, lexicon_contract: dict
) -> None:
    """空库40→25→40可逆且每阶段外键完整、无batch遗留。"""
    for action, target, expected in (
        ("upgrade", "0002_lexicon_statistics", set(lexicon_contract["final_tables"])),
        ("downgrade", "0001_init", set(db_contract["tables"])),
        ("upgrade", "0002_lexicon_statistics", set(lexicon_contract["final_tables"])),
    ):
        getattr(command, action)(migration_config, target)
        migration_config.attributes["connection"].commit()
        assert _tables(tmp_db) == expected
        assert not any(
            name.startswith("_alembic_tmp_") for name in inspect(tmp_db).get_table_names()
        )
        with tmp_db.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_0002_never_disables_foreign_keys(tmp_db: Engine, migration_config: Any) -> None:
    """真实升级SQL轨迹不关闭或延迟SQLite外键检查。"""
    driver = migration_config.attributes["connection"].connection.driver_connection
    statements: list[str] = []
    driver.set_trace_callback(statements.append)
    try:
        command.upgrade(migration_config, "0002_lexicon_statistics")
        migration_config.attributes["connection"].commit()
    finally:
        driver.set_trace_callback(None)
    normalized = ["".join(statement.lower().split()) for statement in statements]
    assert not any(
        "pragmaforeign_keys=off" in statement
        or "pragmaforeign_keys=0" in statement
        or "defer_foreign_keys" in statement
        for statement in normalized
    )
    with tmp_db.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_0002_rejects_offline_without_skipping_preflight(tmp_path: Path) -> None:
    """离线请求遇到0002明确失败且不创建数据库文件。"""
    database = tmp_path / "offline-02b.db"
    config = Config("alembic.ini", output_buffer=StringIO())
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database.as_posix()}")
    with pytest.raises(RuntimeError, match="0002 requires online preflight"):
        command.upgrade(config, "0002_lexicon_statistics", sql=True)
    assert not database.exists()


def test_0002_rejects_external_connection_with_foreign_keys_off(tmp_path: Path) -> None:
    """外部注入连接若未开启外键，0002入口必须中止。"""
    database = tmp_path / "external-off.db"
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    config = Config("alembic.ini")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 0
            config.attributes["connection"] = connection
            with pytest.raises(RuntimeError, match="foreign_keys=1"):
                command.upgrade(config, "0002_lexicon_statistics")
            connection.rollback()
    finally:
        engine.dispose()
