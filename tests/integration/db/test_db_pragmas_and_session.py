"""真实连接、提交、回滚与关闭计数。"""

from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.db.session import create_session_factory, session_scope


class TrackedSession(Session):
    """真实Session子类，仅记录生命周期计数，SQL仍执行在SQLite。"""

    close_calls = 0
    rollback_calls = 0

    def close(self) -> None:
        """计数后真实关闭连接资源。"""
        self.close_calls += 1
        super().close()

    def rollback(self) -> None:
        """计数后真实回滚事务。"""
        self.rollback_calls += 1
        super().rollback()


def test_every_connection_enables_required_sqlite_pragmas(tmp_db: Engine) -> None:
    """两次独立物理连接均初始化三个PRAGMA。"""
    engine = tmp_db  # 复用生产入口和dispose后删除数据库及侧文件的夹具。
    drivers = []
    try:
        for _ in range(2):
            with engine.connect() as connection:
                drivers.append(connection.connection.driver_connection)
                assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
                assert (
                    connection.exec_driver_sql("PRAGMA journal_mode").scalar_one().lower() == "wal"
                )
                assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
            engine.dispose()
        assert drivers[0] is not drivers[1]
    finally:
        engine.dispose()


def test_session_scope_commits_and_closes_on_success(migrated_db: Engine, db_rows: Any) -> None:
    """正常退出提交，可由独立Session读到，close恰好一次。"""
    factory = sessionmaker(migrated_db, class_=TrackedSession)
    with session_scope(factory) as session:
        db_rows.write(session, "quality_metrics", db_rows.row("quality_metrics"))
    assert session.close_calls == 1
    with create_session_factory(migrated_db)() as other:
        assert other.execute(text("SELECT count(*) FROM quality_metrics")).scalar_one() == 1


def test_session_scope_rolls_back_closes_and_reraises_on_error(
    migrated_db: Engine, db_rows: Any
) -> None:
    """写入后抛原异常，真实回滚和关闭各一次，无残留行。"""
    factory = sessionmaker(migrated_db, class_=TrackedSession)
    error = RuntimeError("planned transaction failure")
    with pytest.raises(RuntimeError) as caught:
        with session_scope(factory) as session:
            db_rows.write(session, "quality_metrics", db_rows.row("quality_metrics"))
            raise error
    assert caught.value is error
    assert session.rollback_calls == 1
    assert session.close_calls == 1
    with create_session_factory(migrated_db)() as other:
        assert (
            other.execute(text("SELECT count(*) FROM quality_metrics WHERE id='q1'")).scalar_one()
            == 0
        )
