"""通过Alembic Python API执行真实迁移并采样物理契约。"""

from typing import Any

from alembic import command
from sqlalchemy import Engine, inspect


def _tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names()) - {"alembic_version"}


def _reflected(engine: Engine, table: str) -> dict[str, Any]:
    inspector = inspect(engine)
    pk = inspector.get_pk_constraint(table)
    return {
        "PRIMARY KEY": {pk["name"]: pk["constrained_columns"]},
        "UNIQUE": {c["name"]: c["column_names"] for c in inspector.get_unique_constraints(table)},
        "INDEX": {c["name"]: c["column_names"] for c in inspector.get_indexes(table)},
        "CHECK": {c["name"]: c["sqltext"] for c in inspector.get_check_constraints(table)},
        "FOREIGN KEY": {
            c["name"]: [
                c["constrained_columns"],
                c["referred_table"],
                c["referred_columns"],
                c["options"].get("ondelete"),
            ]
            for c in inspector.get_foreign_keys(table)
        },
    }


def test_baseline_upgrade_downgrade_upgrade_is_schema_reversible(
    tmp_db: Engine, migration_config: Any, db_contract: dict
) -> None:
    """固定0001的schema可逆生命周期，不承诺降级保留数据。"""
    for direction in ("upgrade", "downgrade", "upgrade"):
        getattr(command, direction)(
            migration_config, "base" if direction == "downgrade" else "0001_init"
        )
        migration_config.attributes["connection"].commit()
        if direction == "downgrade":
            assert _tables(tmp_db) & set(db_contract["tables"]) == set()
        else:
            assert _tables(tmp_db) == set(db_contract["tables"])
        assert (
            migration_config.attributes["connection"]
            .exec_driver_sql("PRAGMA foreign_keys")
            .scalar_one()
            == 1
        )
        migration_config.attributes["connection"].commit()


def test_reflected_key_tables_match_approved_physical_contract(
    migrated_db: Engine, db_contract: dict
) -> None:
    """仅三组关键表逐列采样，另核对job_steps复合键。"""
    inspector = inspect(migrated_db)
    for name in ("video_cases", "chat_sessions", "usage_events"):
        expected = db_contract["tables"][name]
        assert {c["name"] for c in inspector.get_columns(name)} == set(expected["columns"])
        assert _reflected(migrated_db, name) == {
            k: v for k, v in expected.items() if k != "columns"
        }
    pk = inspector.get_pk_constraint("job_steps")
    assert pk == {"name": "pk_job_steps", "constrained_columns": ["job_id", "step_name"]}
    assert {
        c["name"]: c["column_names"] for c in inspector.get_unique_constraints("job_steps")
    } == {"uq_job_steps_job_id_step_name": ["job_id", "step_name"]}
    columns = {c["name"] for c in inspector.get_columns("job_steps")}
    assert "job_id" in columns
    assert "run_id" not in columns


def test_migration_creates_no_card02b_or_alias_tables(
    migrated_db: Engine, db_contract: dict
) -> None:
    """0001恰好25表，三列保留且无匿名或改名跨卡FK。"""
    assert _tables(migrated_db) == set(db_contract["tables"])
    assert len(_tables(migrated_db) - set(db_contract["tables"])) == 0
    inspector = inspect(migrated_db)
    for table, (name, local, _parent, _remote, _delete) in db_contract["cross_card"].items():
        fks = inspector.get_foreign_keys(table)
        assert name not in {fk["name"] for fk in fks}
        assert not any(fk["constrained_columns"] == local for fk in fks)
        assert set(local) <= {c["name"] for c in inspector.get_columns(table)}
    assert (
        next(c for c in inspector.get_columns("scoring_runs") if c["name"] == "statistics_set_id")[
            "nullable"
        ]
        is False
    )
