"""仅卡12使用的生产HTTP/SQLite夹具。"""

from collections.abc import Generator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

from tests.api._support import ApiHarness, make_harness


@pytest.fixture
def api(migrated_db: Engine, migration_config: Config) -> Generator[ApiHarness, None, None]:
    """为每个测试建立独立真库和真实ADMIN Cookie，结束后关闭客户端。"""
    command.upgrade(migration_config, "head")
    migration_config.attributes["connection"].commit()
    harness = make_harness(migrated_db)
    try:
        yield harness
    finally:
        harness.client.__exit__(None, None, None)
