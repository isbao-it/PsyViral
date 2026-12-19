"""已批准入口的补充验证：根目录Alembic、真实FTS与ORM时间。"""

from datetime import UTC, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, select, text

from app.db.fts import supports_fts5_trigram
from app.db.session import create_db_engine, create_session_factory, session_scope


def test_alembic_owns_and_disposes_temporary_engine(tmp_path: Path, db_contract: dict) -> None:
    """无注入连接时也经生产入口迁移，所有对象仍限0001。"""
    config = Config("alembic.ini")
    database = tmp_path / "owned.db"
    url = f"sqlite:///{database.as_posix()}"
    config.set_main_option("sqlalchemy.url", url)
    engine = create_db_engine(url)
    try:
        command.upgrade(config, "0001_init")
        assert set(inspect(engine).get_table_names()) - {"alembic_version"} == set(
            db_contract["tables"]
        )
    finally:
        engine.dispose()
        # Windows下删除成功证实迁移自建引擎已释放句柄；失败路径也只清理本测试文件。
        for suffix in ("", "-wal", "-shm"):
            Path(f"{database}{suffix}").unlink(missing_ok=True)
    assert not database.exists()


def test_alembic_offline_sql_is_explicit_and_does_not_open_database(tmp_path: Path) -> None:
    """离线生成SQL不建数据库文件，也不执行02b。"""
    output = StringIO()
    config = Config("alembic.ini", output_buffer=output)
    database = tmp_path / "offline.db"
    config.set_main_option("sqlalchemy.url", f"sqlite:///{database.as_posix()}")
    command.upgrade(config, "0001_init", sql=True)
    assert "CREATE TABLE video_cases" in output.getvalue()
    assert "CREATE TABLE psych_terms" not in output.getvalue()
    assert not database.exists()


def test_alembic_requires_explicit_database_url() -> None:
    """没有目标URL应明确失败，不能猜测真实业务库路径。"""
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", "")
    with pytest.raises(ValueError, match="sqlalchemy.url"):
        command.upgrade(config, "0001_init")


def test_real_fts_probe_preserves_persistent_and_temp_objects(tmp_db: Any) -> None:
    """用当前SQLite真实探测两次，主schema和temp均不残留对象。"""
    with tmp_db.connect() as connection:
        raw = connection.connection.driver_connection

        def objects() -> tuple[list, list]:
            return (
                raw.execute("SELECT type,name FROM sqlite_master ORDER BY name").fetchall(),
                raw.execute("SELECT type,name FROM sqlite_temp_master ORDER BY name").fetchall(),
            )

        before = objects()
        first = supports_fts5_trigram(raw)
        assert type(first) is bool
        assert supports_fts5_trigram(raw) is first
        assert objects() == before


def test_orm_writes_utc_iso_text_and_reads_aware_time(migrated_db: Any) -> None:
    """真实ORM往返后SQLite存UTC文本，服务器时间同样带UTC。"""
    from app.db.models import QualityMetric, User

    factory = create_session_factory(migrated_db)
    local = datetime(2026, 9, 13, 8, tzinfo=timezone(timedelta(hours=8)))
    with session_scope(factory) as session:
        session.add(
            QualityMetric(
                id="time",
                metric_name="time",
                scope="test",
                value=1,
                sample_count=1,
                window_start=local,
                window_end=local,
                details_json="{}",
            )
        )
        session.add(
            User(
                id="u-time",
                normalized_email="utc@example.invalid",
                password_hash="test",
                role="USER",
                status="enabled",
                token_version=0,
                quota_enabled=False,
            )
        )
    with factory() as session:
        metric = session.get(QualityMetric, "time")
        assert metric.window_start == datetime(2026, 9, 13, tzinfo=UTC)
        assert (
            session.execute(
                text("SELECT window_start FROM quality_metrics WHERE id='time'")
            ).scalar_one()
            == "2026-09-13T00:00:00+00:00"
        )
        assert session.scalar(select(User.created_at)).utcoffset() == timedelta(0)
