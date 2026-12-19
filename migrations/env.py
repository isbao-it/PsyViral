"""Alembic环境：外部连接或显式URL均复用生产连接约定。"""

from alembic import context
from sqlalchemy import Connection

from app.db import models  # noqa: F401  导入以注册02a+02b最终40表。
from app.db.base import Base
from app.db.session import create_db_engine

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    """从命令行或配置读取明确目标，绝不猜测业务库路径。"""
    url = context.get_x_argument(as_dictionary=True).get("db_url") or config.get_main_option(
        "sqlalchemy.url"
    )
    if not url:
        raise ValueError("必须显式提供 sqlalchemy.url 或 -x db_url")
    return url


def _run(connection: Connection) -> None:
    """在传入连接内执行迁移，事务与外键配置仍由生产入口控制。"""
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    supplied_connection = config.attributes.get("connection")
    if supplied_connection is not None:
        _run(supplied_connection)
    else:
        engine = create_db_engine(_url())
        try:
            with engine.connect() as connection:
                _run(connection)
        finally:
            engine.dispose()
