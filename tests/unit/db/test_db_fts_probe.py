"""仅模拟能力探测协议；数据库约束不在这里模拟。"""

import sqlite3
from typing import Any

import pytest

from app.db.fts import supports_fts5_trigram


class ProbeConnection:
    """跟踪探测对象和SQL；error模拟SQLite缺少FTS/tokenizer。"""

    def __init__(self, error: Exception | None = None) -> None:
        """保存要在CREATE时抛出的异常及初始对象集合。"""
        self.error = error
        self.objects = {"existing_business_table"}
        self.calls: list[str] = []

    def execute(self, sql: str) -> Any:
        """模拟临时虚表创建与删除，其他SQL立即失败。"""
        self.calls.append(sql)
        if sql.startswith("CREATE VIRTUAL TABLE temp."):
            assert "fts5" in sql and "trigram" in sql
            if self.error is not None:
                raise self.error
            self.objects.add(sql.split()[3])
        elif sql.startswith("DROP TABLE temp."):
            self.objects.remove(sql.split()[2])
        else:
            raise AssertionError(sql)


def test_fts5_trigram_probe_returns_true_when_supported() -> None:
    """支持时精确True，临时对象被清理，未调用回退。"""
    connection = ProbeConnection()
    before = connection.objects.copy()
    assert supports_fts5_trigram(connection) is True
    assert connection.objects == before
    assert len(connection.calls) == 2


@pytest.mark.parametrize("message", ["no such tokenizer: trigram", "no such module: fts5"])
def test_fts5_trigram_probe_returns_false_without_persistent_objects(message: str) -> None:
    """只把明确缺能力转换为False，失败创建不留下对象。"""
    connection = ProbeConnection(sqlite3.OperationalError(message))
    before = connection.objects.copy()
    assert supports_fts5_trigram(connection) is False
    assert connection.objects == before
    assert len(connection.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("programming error"),
        sqlite3.OperationalError("attempt to write a readonly database"),
    ],
)
def test_fts5_trigram_probe_does_not_swallow_unrelated_errors(error: Exception) -> None:
    """无关编程或操作错误原样重抛，不伪装为缺能力。"""
    connection = ProbeConnection(error)
    before = connection.objects.copy()
    with pytest.raises(type(error)) as caught:
        supports_fts5_trigram(connection)
    assert caught.value is error
    assert connection.objects == before
