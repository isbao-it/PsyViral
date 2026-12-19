"""卡02b迁移冻结值、依赖边界与基线哈希检查。"""

import ast
import hashlib
import json
from importlib.metadata import version
from pathlib import Path


def _tree() -> ast.Module:
    """解析0002源码供静态边界检查。"""
    return ast.parse(
        Path("migrations/versions/0002_lexicon_statistics.py").read_text(encoding="utf-8")
    )


def test_02b_environment_and_frozen_baseline() -> None:
    """依赖版本、基础层方向和冻结0001哈希均精确不变。"""
    expected = {
        "sqlalchemy": "2.0.52",
        "alembic": "1.19.2",
        "pytest": "9.1.1",
        "pytest-cov": "7.1.0",
    }
    assert {name: version(name) for name in expected} == expected
    assert (
        hashlib.sha256(Path("migrations/versions/0001_init.py").read_bytes()).hexdigest()
        == "07957272871096bdb2d66a6a19f90876b8cf4d2fd7eca152c4af3b2f1ef4e148"
    )
    forbidden = ("app.repositories", "app.services", "app.application", "app.agents", "app.api")
    hits: list[str] = []
    for path in Path("app/db").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                hits.extend(alias.name for alias in node.names if alias.name.startswith(forbidden))
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith(forbidden):
                hits.append(node.module or "")
    assert hits == []


def test_0002_freezes_literals_and_has_only_approved_ddl() -> None:
    """0002独立冻结15表与11条CHECK，不动态导入ORM或领域枚举。"""
    tree = _tree()
    imports = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    imports += [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    ]
    assert not any(name.startswith(("app.db", "app.domain")) for name in imports)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    tables = {ast.literal_eval(node.args[0]) for node in calls if node.func.attr == "create_table"}
    contract = json.loads(
        Path("tests/unit/db/approved_02b_contract.json").read_text(encoding="utf-8")
    )
    assert tables == set(contract["tables"])
    checks = {
        next(
            ast.literal_eval(item.value) for item in node.keywords if item.arg == "name"
        ): ast.literal_eval(node.args[0])
        for node in calls
        if node.func.attr == "CheckConstraint"
    }
    expected_checks = {
        item["physical"]: item["expression"]
        for table in contract["tables"].values()
        for item in table["CHECK"]
    }
    assert checks == expected_checks
    source = ast.unparse(tree)
    assert "CARD02B_NONEMPTY_CHILDREN" in source
    assert "0002 requires online preflight" in source
    assert "foreign_keys=OFF" not in source and "foreign_keys = OFF" not in source
