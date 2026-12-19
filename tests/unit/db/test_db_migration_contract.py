"""静态检查基线声明；真实DDL生命周期在integration验证。"""

import ast
import re
from pathlib import Path


def _tree() -> ast.Module:
    return ast.parse(Path("migrations/versions/0001_init.py").read_text(encoding="utf-8"))


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == name
    ]


def test_baseline_freezes_enum_literals_without_domain_import(db_contract: dict) -> None:
    """基线CHECK使用冻结字面量，禁止动态引用领域或当前ORM。"""
    tree = _tree()
    imports = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    imports += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not any(n.startswith(("app.domain", "app.db")) for n in imports)
    checks = {
        next(ast.literal_eval(k.value) for k in n.keywords if k.arg == "name"): ast.literal_eval(
            n.args[0]
        )
        for n in _calls(tree, "CheckConstraint")
    }
    expected = {n: e for t in db_contract["tables"].values() for n, e in t["CHECK"].items()}
    assert checks == expected
    assert len([n for n in checks if n.endswith("_values")]) == 9


def test_baseline_downgrade_documents_schema_only_reversibility() -> None:
    """降级仅承诺schema，不误报数据保留。"""
    tree = _tree()
    downgrade = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade"
    )
    assert "schema 可逆，不承诺保留业务数据" in ast.get_docstring(downgrade)


def test_migration_declares_exactly_card02a_tables(db_contract: dict) -> None:
    """静态声明恰好25表，跨卡列保留但不能换名偷建FK。"""
    tree = _tree()
    tables = {ast.literal_eval(n.args[0]): n for n in _calls(tree, "create_table")}
    assert set(tables) == set(db_contract["tables"])
    for table, (name, local, parent, _remote, _delete) in db_contract["cross_card"].items():
        node = tables[table]
        columns = {ast.literal_eval(n.args[0]): n for n in _calls(node, "Column")}
        assert set(local) <= set(columns)
        for fk in _calls(node, "ForeignKeyConstraint"):
            assert ast.literal_eval(fk.args[0]) != local
        for fk in _calls(node, "ForeignKey"):
            assert not re.match(re.escape(parent) + r"\.", ast.literal_eval(fk.args[0]))
        assert name not in ast.unparse(node)
    col = next(
        n
        for n in _calls(tables["scoring_runs"], "Column")
        if ast.literal_eval(n.args[0]) == "statistics_set_id"
    )
    assert next(ast.literal_eval(k.value) for k in col.keywords if k.arg == "nullable") is False
