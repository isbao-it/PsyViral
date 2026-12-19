"""卡02b最终ORM结构与冻结物理名契约。"""

import hashlib
import json
from pathlib import Path
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, PrimaryKeyConstraint, UniqueConstraint

from app.db import models
from app.db.base import Base

assert models is not None


def _contract() -> dict[str, Any]:
    """读取用户批准卡面冻结值，不从ORM反向生成期望。"""
    path = Path(__file__).with_name("approved_02b_contract.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _physical(canonical: str) -> str:
    """按架构§9.8.1重算63字符物理名。"""
    if len(canonical) <= 63:
        return canonical
    return canonical[:46].rstrip("_") + "_" + hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _objects(table: Any) -> dict[str, dict[str, Any]]:
    """把ORM表的命名对象整理为可比较结构。"""
    result: dict[str, dict[str, Any]] = {
        kind: {} for kind in ("PRIMARY KEY", "UNIQUE", "INDEX", "CHECK", "FOREIGN KEY")
    }
    for constraint in table.constraints:
        if isinstance(constraint, CheckConstraint):
            result["CHECK"][constraint.name] = {"expression": str(constraint.sqltext)}
        elif isinstance(constraint, ForeignKeyConstraint):
            result["FOREIGN KEY"][constraint.name] = {
                "columns": list(constraint.column_keys),
                "parent": constraint.referred_table.name,
                "remote_columns": [element.column.name for element in constraint.elements],
                "ondelete": constraint.ondelete,
            }
        elif isinstance(constraint, PrimaryKeyConstraint):
            result["PRIMARY KEY"][constraint.name] = {"columns": list(constraint.columns.keys())}
        else:
            assert isinstance(constraint, UniqueConstraint)
            result["UNIQUE"][constraint.name] = {"columns": list(constraint.columns.keys())}
    result["INDEX"] = {
        index.name: {"columns": list(index.columns.keys())} for index in table.indexes
    }
    return result


def _expected_objects(table: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """去掉冻结清单中的规范名字段，保留实际结构期望。"""
    return {
        kind: {
            item["physical"]: {
                key: value for key, value in item.items() if key not in {"canonical", "physical"}
            }
            for item in table[kind]
        }
        for kind in ("PRIMARY KEY", "UNIQUE", "INDEX", "CHECK", "FOREIGN KEY")
    }


def test_02b_table_and_object_manifest() -> None:
    """新增15表、87个自有对象及最终40表必须精确相等。"""
    contract = _contract()
    assert set(Base.metadata.tables) == set(contract["final_tables"])
    assert set(contract["tables"]) == set(contract["group_a"] + contract["group_b"])
    assert len(contract["group_a"]) == 9
    assert len(contract["group_b"]) == 6
    actual_count = 0
    for name, expected in contract["tables"].items():
        table = Base.metadata.tables[name]
        assert list(table.c.keys()) == [column["name"] for column in expected["columns"]]
        actual = _objects(table)
        assert actual == _expected_objects(expected), name
        actual_count += sum(len(group) for group in actual.values())
    assert actual_count == contract["counts"]["own_objects"] == 87


def test_02b_physical_names_sha256_and_reverse_unique() -> None:
    """全部规范名按同一SHA-256规则推导，8条截断且最终无碰撞。"""
    contract = _contract()
    own = [
        item
        for table in contract["tables"].values()
        for kind in ("PRIMARY KEY", "UNIQUE", "INDEX", "CHECK", "FOREIGN KEY")
        for item in table[kind]
    ]
    cross = list(contract["cross_card"].values())
    assert all(item["physical"] == _physical(item["canonical"]) for item in own + cross)
    assert sum(item["canonical"] != item["physical"] for item in own + cross) == 8
    old = json.loads(Path("tests/unit/db/approved_contract.json").read_text(encoding="utf-8"))
    old_names = {
        name
        for table in old["tables"].values()
        for kind in ("PRIMARY KEY", "UNIQUE", "INDEX", "CHECK", "FOREIGN KEY")
        for name in table[kind]
    }
    names = old_names | {item["physical"] for item in own + cross}
    assert len(old_names) == 116
    assert len(own) == 87
    assert len(cross) == 3
    assert len(names) == contract["counts"]["final_objects"] == 206
    assert all(name.isascii() and len(name) <= 63 for name in names)


def test_final_orm_has_three_cross_card_foreign_keys() -> None:
    """最终ORM逐字包含仅由0002创建的三条跨卡FK。"""
    contract = _contract()
    for table_name, expected in contract["cross_card"].items():
        actual = _objects(Base.metadata.tables[table_name])["FOREIGN KEY"]
        physical = expected["physical"]
        assert actual[physical] == {
            key: value for key, value in expected.items() if key not in {"canonical", "physical"}
        }


def test_02a_baseline_and_final_metadata_are_isolated(db_metadata: Any, db_contract: dict) -> None:
    """冻结0001 metadata保持25表，最终metadata保持40表且互不删改。"""
    contract = _contract()
    assert set(db_metadata.tables) == set(db_contract["tables"])
    assert set(Base.metadata.tables) == set(contract["final_tables"])
    for table_name, expected in contract["cross_card"].items():
        physical = expected["physical"]
        assert physical not in _objects(db_metadata.tables[table_name])["FOREIGN KEY"]
        assert physical in _objects(Base.metadata.tables[table_name])["FOREIGN KEY"]
