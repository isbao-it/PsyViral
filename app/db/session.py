"""单一SQLite引擎入口与短事务；每个工作线程独立取得Session。"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import ConnectionPoolEntry


def create_db_engine(url: str) -> Engine:
    """创建按项目约定初始化每个物理连接的SQLite引擎。

    Args:
        url: 调用方提供的SQLite URL；测试必须使用临时文件库。

    Returns:
        惰性建立连接的引擎，调用方用毕负责dispose。
    """
    # 数据入口是显式URL，不在模块导入时读取或创建真实业务数据库。
    engine = create_engine(url, connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _configure(connection: sqlite3.Connection, record: ConnectionPoolEntry) -> None:
        # SQLite旧事务模式不为DDL/SELECT自动BEGIN；统一由下方事件开启事务，
        # 同时确保PRAGMA在事务外执行，避免foreign_keys在事务内设置无效。
        connection.isolation_level = None
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA busy_timeout=5000")  # 卡02a GWT-02：5秒忙等待。
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
        finally:
            cursor.close()

    @event.listens_for(engine, "begin")
    def _begin(connection: Connection) -> None:
        connection.exec_driver_sql("BEGIN")

    return engine


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """返回绑定引擎的Session工厂，每次调用产生独立会话。

    Args:
        engine: 已由create_db_engine配置的引擎。

    Returns:
        提交后保留已加载字段的工厂；Session不得跨线程共享。
    """
    return sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """提供正常提交、失败回滚并始终关闭的短事务作用域。

    Args:
        factory: 每次调用创建独立Session的工厂。

    Yields:
        当前事务会话；退出时会提交数据库写入或回滚后重抛异常。
    """
    session = factory()
    try:
        yield session
        session.commit()
    except BaseException:
        # 必须撤销同一请求内全部写入；吞异常会让调用方误以为已提交。
        session.rollback()
        raise
    finally:
        session.close()
