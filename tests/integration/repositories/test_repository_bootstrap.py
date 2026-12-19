"""卡03最终数据库版本、表集合与物理命名合同。"""

from __future__ import annotations

from collections import Counter

from sqlalchemy import Engine, inspect, text

from app.db import models
from app.db.base import Base


def test_repository_database_is_exactly_at_0003(repository_db: Engine) -> None:
    """仓储真库必须精确位于0003且含40表、208个命名对象。"""
    inspector = inspect(repository_db)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    assert len(tables) == 40
    with repository_db.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
            "0003_usage_event_idempotency_scope"
        )

    names: dict[str, str] = {}
    counts: Counter[str] = Counter()
    usage_unique_indexes: dict[str, dict] = {}
    for table in sorted(tables):
        pk = inspector.get_pk_constraint(table)
        assert pk["name"]
        names[pk["name"]] = f"{table}:PK"
        counts["PK"] += 1
        for constraint in inspector.get_unique_constraints(table):
            assert constraint["name"] not in names
            names[constraint["name"]] = f"{table}:UQ"
            counts["UQ"] += 1
        for index in inspector.get_indexes(table):
            assert index["name"] not in names
            kind = "UQ" if index.get("unique") else "IX"
            names[index["name"]] = f"{table}:{kind}"
            counts[kind] += 1
            if table == "usage_events" and index.get("unique"):
                usage_unique_indexes[index["name"]] = index
        for constraint in inspector.get_check_constraints(table):
            assert constraint["name"] not in names
            names[constraint["name"]] = f"{table}:CK"
            counts["CK"] += 1
        for constraint in inspector.get_foreign_keys(table):
            assert constraint["name"] not in names
            names[constraint["name"]] = f"{table}:FK"
            counts["FK"] += 1

    assert counts == Counter({"PK": 40, "UQ": 35, "IX": 26, "CK": 23, "FK": 84})
    assert len(names) == 208
    assert "uq_usage_events_principal_type_request_id" not in names
    expected = {
        "uq_usage_events_user_id_request_id": (
            ["user_id", "request_id"],
            "principal_type = 'USER'",
        ),
        "uq_usage_events_guest_device_id_request_id": (
            ["guest_device_id", "request_id"],
            "principal_type = 'GUEST'",
        ),
        "uq_usage_events_request_id": (["request_id"], "principal_type = 'SYSTEM'"),
    }
    assert set(usage_unique_indexes) == set(expected)
    for name, (columns, predicate) in expected.items():
        index = usage_unique_indexes[name]
        assert index["column_names"] == columns
        assert str(index["dialect_options"]["sqlite_where"]) == predicate

    orm_names = {
        constraint.name
        for table in Base.metadata.tables.values()
        for constraint in table.constraints
    } | {index.name for table in Base.metadata.tables.values() for index in table.indexes}
    assert None not in orm_names
    assert len(Base.metadata.tables) == 40
    assert len(orm_names) == 208
    assert orm_names == set(names)
    assert "uq_usage_events_principal_type_request_id" not in orm_names

    orm_usage_unique_indexes = {
        index.name: index for index in models.UsageEvent.__table__.indexes if index.unique
    }
    assert set(orm_usage_unique_indexes) == set(expected)
    for name, (columns, predicate) in expected.items():
        index = orm_usage_unique_indexes[name]
        assert [column.name for column in index.columns] == columns
        assert str(index.dialect_options["sqlite"]["where"]) == predicate
