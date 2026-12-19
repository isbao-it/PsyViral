"""按架构§9.8检查完整物理对象，逐列反射另由集成测试采样。"""

import ast
import re
from importlib.metadata import version
from pathlib import Path
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint

from app.domain import entities

ENUMS = {
    ("users", "role"): entities.Role,
    ("chat_messages", "role"): entities.MessageRole,
    ("script_versions", "origin"): entities.ScriptOrigin,
    ("ai_proposals", "status"): entities.ProposalDecision,
    ("usage_events", "principal_type"): entities.PrincipalType,
    ("usage_events", "status"): entities.UsageStatus,
    ("job_steps", "step_name"): entities.PipelineStep,
    ("job_steps", "status"): entities.JobState,
    ("job_runs", "status"): entities.JobState,
}


def _objects(table: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        k: {} for k in ("PRIMARY KEY", "UNIQUE", "INDEX", "CHECK", "FOREIGN KEY")
    }
    for c in table.constraints:
        if isinstance(c, CheckConstraint):
            result["CHECK"][c.name] = str(c.sqltext)
        elif isinstance(c, ForeignKeyConstraint):
            result["FOREIGN KEY"][c.name] = [
                list(c.column_keys),
                c.referred_table.name,
                [e.column.name for e in c.elements],
                c.ondelete,
            ]
        else:
            kind = "PRIMARY KEY" if isinstance(c, PrimaryKeyConstraint) else "UNIQUE"
            assert isinstance(c, (PrimaryKeyConstraint, UniqueConstraint))
            result[kind][c.name] = list(c.columns.keys())
    result["INDEX"] = {i.name: list(i.columns.keys()) for i in table.indexes}
    return result


def test_db_dependencies_are_available() -> None:
    """四包必须已安装，缺包不得用安装动作掩盖。"""
    for name in ("sqlalchemy", "alembic", "pytest", "pytest-cov"):
        assert version(name)
    assert tuple(map(int, version("sqlalchemy").split(".")[:2])) >= (2, 0)


def test_db_layer_has_no_forbidden_imports() -> None:
    """扫描基础设施导入，阻止依赖上层和动态绕过。"""
    forbidden = ("app.repositories", "app.services", "app.application", "app.agents", "app.api")
    hits = []
    for path in Path("app/db").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [
                    node.module or "",
                    *((node.module or "") + "." + a.name for a in node.names),
                ]
            elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                if name in ("__import__", "import_module"):
                    names = [ast.literal_eval(node.args[0])]
            hits.extend(n for n in names if n.startswith(forbidden))
    assert hits == []


def test_model_metadata_contains_exactly_card02a_tables(
    db_metadata: Any, db_contract: dict
) -> None:
    """精确25表集合，遗漏和多建都必须失败。"""
    assert set(db_metadata.tables) == set(db_contract["tables"])


def test_model_metadata_excludes_card02b_tables_and_alias_names(
    db_metadata: Any, db_contract: dict
) -> None:
    """白名单外任何02b表、别名和空壳命中数都为零。"""
    assert len(set(db_metadata.tables) - set(db_contract["tables"])) == 0
    assert not set(db_metadata.tables) & {
        "psych_terms",
        "statistics_sets",
        "weekly_run_inputs",
        "sessions",
        "messages",
        "proposals",
    }


def test_orm_enum_checks_match_card01_values(db_metadata: Any, db_contract: dict) -> None:
    """九列枚举同时对齐卡01和已冻结文档，不自创值。"""
    assert len(ENUMS) == 9
    for (table, column), enum in ENUMS.items():
        name = f"ck_{table}_{column}_values"
        expr = _objects(db_metadata.tables[table])["CHECK"][name]
        assert set(re.findall("'([^']+)'", expr)) == {v.value for v in enum}
        assert expr == db_contract["tables"][table]["CHECK"][name]


def test_named_checks_use_ck_prefix_and_exact_names(db_metadata: Any, db_contract: dict) -> None:
    """全部CHECK的名称和表达式相等，包括三个跨列不变量。"""
    for name, table in db_metadata.tables.items():
        actual = _objects(table)["CHECK"]
        assert actual == db_contract["tables"][name]["CHECK"]
        assert all(n.startswith("ck_") for n in actual)


def test_named_unique_and_foreign_key_constraints_match_approved_names(
    db_metadata: Any, db_contract: dict
) -> None:
    """完整对象按字面名、列顺序和RESTRICT比较，跨卡FK必须缺席。"""
    names = []
    assert set(db_metadata.tables) == set(db_contract["tables"])
    for name, table in db_metadata.tables.items():
        actual = _objects(table)
        expected = {k: v for k, v in db_contract["tables"][name].items() if k != "columns"}
        assert actual == expected, name
        names.extend(n for group in actual.values() for n in group)
    assert all(n.isascii() and len(n) <= 63 and re.fullmatch("[a-z0-9_]+", n) for n in names)
    # 当前批准全集不触发截断；反向唯一避免命名碰撞进入后续迁移。
    assert len(names) == len(set(names))
    for table, (name, columns, _parent, _remote, _delete) in db_contract["cross_card"].items():
        t = db_metadata.tables[table]
        assert name not in _objects(t)["FOREIGN KEY"]
        for col in columns:
            assert col in t.c
            assert len(t.c[col].foreign_keys) == 0
    assert db_metadata.tables["scoring_runs"].c.statistics_set_id.nullable is False
    assert len(db_metadata.tables["usage_daily"].c.principal_id.foreign_keys) == 0
    for name in ("case_term_labels", "scoring_items", "job_steps"):
        assert set(db_metadata.tables[name].c.keys()) == set(db_contract["tables"][name]["columns"])
        assert "id" not in db_metadata.tables[name].c


def test_job_steps_uses_job_id_not_run_id(db_metadata: Any, db_contract: dict) -> None:
    """任务步骤采用原有复合键，不增加id或改名run_id。"""
    table = db_metadata.tables["job_steps"]
    assert set(table.c.keys()) == set(db_contract["tables"]["job_steps"]["columns"])
    assert list(table.primary_key.columns.keys()) == ["job_id", "step_name"]
    assert _objects(table)["UNIQUE"] == {"uq_job_steps_job_id_step_name": ["job_id", "step_name"]}


def test_case_foreign_keys_use_on_delete_restrict(db_metadata: Any, db_contract: dict) -> None:
    """九张案例表包含词标签的两条卡内FK，全部RESTRICT。"""
    for name in list(db_contract["tables"])[:9]:
        assert (
            _objects(db_metadata.tables[name])["FOREIGN KEY"]
            == db_contract["tables"][name]["FOREIGN KEY"]
        )
    assert len(db_metadata.tables["case_term_labels"].foreign_key_constraints) == 2
