"""跨测试层共享的基础夹具。"""

from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, Index, MetaData, Table

from app.db.session import create_db_engine


@pytest.fixture
def tmp_db(tmp_path: Path) -> Generator[Engine, None, None]:
    """创建启用项目约定 PRAGMA 的临时 SQLite 引擎。

    Args:
        tmp_path: pytest 为当前测试创建的临时目录。

    Yields:
        已启用外键、WAL 和忙等待设置的 SQLAlchemy 引擎。
    """
    database_path = tmp_path / "test.db"
    engine = create_db_engine(f"sqlite:///{database_path.as_posix()}")

    try:
        with engine.connect():
            pass
        yield engine
    finally:
        engine.dispose()
        for suffix in ("", "-wal", "-shm"):
            Path(f"{database_path}{suffix}").unlink(missing_ok=True)


@pytest.fixture
def fake_clock() -> Callable[[], datetime]:
    """返回固定的 UTC 时钟，供时间相关测试注入。"""
    fixed_time = datetime(2026, 9, 4, tzinfo=UTC)

    def now() -> datetime:
        return fixed_time

    return now


@pytest.fixture
def db_contract() -> dict[str, Any]:
    """返回按批准文档冻结的物理契约，不从实现生成期望。"""
    path = Path(__file__).parent / "unit/db/approved_contract.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def db_metadata() -> Any:
    """直接捕获冻结0001声明，返回与最终ORM互不裁剪的基线metadata。"""

    class BaselineOperations:
        """接收0001的建表调用，构造独立SQLAlchemy metadata。"""

        def __init__(self) -> None:
            self.metadata = MetaData()

        def create_table(self, name: str, *items: Any) -> None:
            """按0001原始列和约束登记一张表。"""
            Table(name, self.metadata, *items)

        def create_index(self, name: str, table: str, columns: list[str]) -> None:
            """按0001原始列序登记命名索引。"""
            Index(name, *(self.metadata.tables[table].c[column] for column in columns))

    migration = importlib.import_module("migrations.versions.0001_init")
    collector = BaselineOperations()
    original = migration.op
    try:
        migration.op = collector
        migration.upgrade()
    finally:
        migration.op = original
    return collector.metadata


@pytest.fixture
def lexicon_contract() -> dict[str, Any]:
    """返回从用户批准卡面独立冻结的02b物理契约。"""
    path = Path(__file__).parent / "unit/db/approved_02b_contract.json"
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def migration_config(tmp_db: Engine) -> Generator[Config, None, None]:
    """给 Alembic 注入独立临时连接，迁移在 pytest 进程内执行。"""
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", tmp_db.url.render_as_string(hide_password=False))
    with tmp_db.connect() as connection:
        config.attributes["connection"] = connection
        yield config


@pytest.fixture
def migrated_db(tmp_db: Engine, migration_config: Config) -> Engine:
    """只安装0001并返回临时引擎，禁止随未来 head 自动升级02b。"""
    command.upgrade(migration_config, "0001_init")
    migration_config.attributes["connection"].commit()
    return tmp_db


@pytest.fixture
def lexicon_stats_db(tmp_db: Engine, migration_config: Config) -> Engine:
    """连续安装0001与0002，返回仅供卡02b测试的临时引擎。"""
    command.upgrade(migration_config, "0002_lexicon_statistics")
    migration_config.attributes["connection"].commit()
    return tmp_db


@pytest.fixture
def lexicon_rows(lexicon_stats_db: Engine) -> Any:
    """返回绑定卡02b临时库的数据构造器。"""
    from tests.integration.db.test_lexicon_stats_helpers import LexiconRows

    return LexiconRows(lexicon_stats_db)
