"""FTS5 trigram能力探测，不创建业务索引或执行应用层回退。"""

import sqlite3
from typing import Protocol
from uuid import uuid4


class ProbeConnection(Protocol):
    """探测需要的最小SQLite DB-API执行接口。"""

    def execute(self, sql: str) -> object:
        """执行探测DDL；sql为本模块生成的临时对象语句。"""
        ...


def supports_fts5_trigram(connection: ProbeConnection) -> bool:
    """返回连接是否支持trigram，只将明确的缺能力异常转换为False。

    Args:
        connection: 已打开的SQLite DB-API连接，所有权仍归调用方。

    Returns:
        是否支持FTS5 trigram；无关异常原样抛出。
    """
    # 临时schema与唯一名称避免污染业务表、覆盖调用方已有探测对象。
    name = "temp.fts_probe_" + uuid4().hex
    try:
        connection.execute(f"CREATE VIRTUAL TABLE {name} USING fts5(content, tokenize='trigram')")
    except sqlite3.OperationalError as error:
        if str(error).lower() in ("no such module: fts5", "no such tokenizer: trigram"):
            return False
        raise
    else:
        connection.execute(f"DROP TABLE {name}")
        return True
