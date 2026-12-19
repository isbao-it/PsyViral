"""12-08：分层、持久状态与禁用能力冻结守卫。"""

import ast
import inspect
import tomllib
from collections import Counter
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy import inspect as sa_inspect

from app.api.schemas import AcceptedJobResponse
from app.db.base import Base
from app.domain.entities import JobState
from app.domain.ports import ApiReadRepositoryPort
from app.repositories.api import ApiReadRepository

ROOT = Path(__file__).parents[2]


def test_api_layering_port_and_forbidden_features() -> None:
    """API层无低层导入，读仓储精确实现端口且源码不含流式能力。"""
    assert {item.value for item in JobState} == {"RUNNING", "SUCCESS", "FAILED", "RESUMED"}
    assert issubclass(ApiReadRepository, ApiReadRepositoryPort)
    expected_methods = {
        name
        for name, value in ApiReadRepositoryPort.__dict__.items()
        if callable(value) and not name.startswith("_")
    }
    actual_methods = {
        name
        for name, value in ApiReadRepository.__dict__.items()
        if callable(value) and not name.startswith("_")
    }
    assert actual_methods == expected_methods
    assert len(expected_methods) == 13
    assert set(AcceptedJobResponse.model_fields) == {
        "job_id",
        "status",
        "replayed",
        "accepted_at",
    }
    assert AcceptedJobResponse.model_fields["status"].default == "QUEUED"
    guarded_paths = [
        *sorted((ROOT / "app/api").glob("*.py")),
        ROOT / "app/application/api.py",
        ROOT / "app/repositories/api.py",
        ROOT / "app/main.py",
    ]
    for path in guarded_paths:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imports = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        imports.update(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )
        if path.parent == ROOT / "app/api":
            assert not any(
                name == denied or name.startswith(f"{denied}.")
                for name in imports
                for denied in ("app.repositories", "app.db", "sqlalchemy")
            )
        assert "EventSourceResponse" not in source
        assert "WebSocket" not in source
        assert "JobState.QUEUED" not in source
    for method in expected_methods:
        port_signature = inspect.signature(getattr(ApiReadRepositoryPort, method))
        repository_signature = inspect.signature(getattr(ApiReadRepository, method))
        assert tuple(repository_signature.parameters) == tuple(port_signature.parameters)
        assert repository_signature.return_annotation is not inspect.Signature.empty


def test_database_freeze_preserves_40_tables_208_names_and_0003(
    migrated_db: Engine,
    migration_config: Config,
) -> None:
    """真SQLite必须保持卡12零迁移基线：40表、208物理名和0003 head。"""
    command.upgrade(migration_config, "head")
    migration_config.attributes["connection"].commit()
    inspector = sa_inspect(migrated_db)
    tables = set(inspector.get_table_names()) - {"alembic_version"}
    names: set[str] = set()
    counts: Counter[str] = Counter()
    for table in sorted(tables):
        names.add(inspector.get_pk_constraint(table)["name"])
        counts["PK"] += 1
        for constraint in inspector.get_unique_constraints(table):
            names.add(constraint["name"])
            counts["UQ"] += 1
        for index in inspector.get_indexes(table):
            names.add(index["name"])
            counts["UQ" if index.get("unique") else "IX"] += 1
        for constraint in inspector.get_check_constraints(table):
            names.add(constraint["name"])
            counts["CK"] += 1
        for constraint in inspector.get_foreign_keys(table):
            names.add(constraint["name"])
            counts["FK"] += 1

    assert len(tables) == 40
    assert counts == Counter({"PK": 40, "UQ": 35, "IX": 26, "CK": 23, "FK": 84})
    assert len(names) == 208
    assert len(Base.metadata.tables) == 40
    with migrated_db.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == (
            "0003_usage_event_idempotency_scope"
        )


def test_dependency_versions_remain_at_card12_baseline() -> None:
    """卡12不得借接口实现新增、删除或改写项目依赖声明。"""
    document = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert document["project"]["dependencies"] == [
        "alembic",
        "argon2-cffi==25.1.0",
        "apscheduler",
        "fastapi",
        "faster-whisper==1.2.1",
        "httpx",
        "opencc-python-reimplemented==0.1.7",
        "passlib[bcrypt]",
        "pydantic>=2",
        "pydantic-settings",
        "pytest",
        "pytest-asyncio",
        "pytest-cov",
        "python-jose[cryptography]",
        "ruff",
        "sqlalchemy>=2.0",
        "uvicorn",
    ]
