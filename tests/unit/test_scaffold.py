"""项目脚手架验收测试。"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy import Engine, text

APP_PACKAGES = (
    "app.domain",
    "app.core",
    "app.db",
    "app.repositories",
    "app.adapters",
    "app.services",
    "app.agents",
    "app.application",
    "app.scheduler",
    "app.api",
)


def test_app_packages_are_importable() -> None:
    """所有规划中的后端子包都应可导入。"""
    for package_name in APP_PACKAGES:
        assert importlib.import_module(package_name)


def test_tmp_db_enables_required_sqlite_pragmas(tmp_db: Engine) -> None:
    """临时数据库应启用约定的 SQLite 连接参数。"""
    database_path = Path(str(tmp_db.url.database))
    assert database_path.exists()

    with tmp_db.connect() as connection:
        assert connection.execute(text("PRAGMA foreign_keys")).scalar_one() == 1
        assert connection.execute(text("PRAGMA journal_mode")).scalar_one().lower() == "wal"
        assert connection.execute(text("PRAGMA busy_timeout")).scalar_one() == 5000


def test_fake_clock_is_fixed(fake_clock: Callable[[], datetime]) -> None:
    """测试时钟应返回固定且带时区的时间。"""
    first = fake_clock()
    second = fake_clock()

    assert first == second
    assert first.tzinfo is not None
