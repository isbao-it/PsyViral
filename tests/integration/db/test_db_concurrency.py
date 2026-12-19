"""两个独立Session的WAL短事务正确性；超时仅防测试挂死。"""

from threading import Barrier, Lock, Thread
from typing import Any

from sqlalchemy import Engine

from app.db.session import create_session_factory, session_scope


def test_two_independent_sessions_commit_200_short_writes_without_lock_error(
    migrated_db: Engine, db_rows: Any
) -> None:
    """两线程各100次提交，无应用重试，最终200行且异常列表为空。"""
    factory = create_session_factory(migrated_db)
    barrier = Barrier(2)
    guard = Lock()
    errors: list[BaseException] = []
    sessions: list[Any] = []
    connections: list[Any] = []
    commits = [0, 0]

    def worker(worker_id: int) -> None:
        try:
            # 首次连接在barrier前各自取得，验证确实是独立物理连接。
            with session_scope(factory) as session:
                with guard:
                    sessions.append(session)
                    connections.append(session.connection().connection.driver_connection)
                barrier.wait(timeout=20)
                db_rows.write(
                    session, "quality_metrics", db_rows.row("quality_metrics", id=f"{worker_id}-0")
                )
            commits[worker_id] += 1
            for index in range(1, 100):
                with session_scope(factory) as session:
                    db_rows.write(
                        session,
                        "quality_metrics",
                        db_rows.row("quality_metrics", id=f"{worker_id}-{index}"),
                    )
                commits[worker_id] += 1
        except BaseException as error:
            with guard:
                errors.append(error)

    threads = [
        Thread(target=worker, args=(i,), daemon=True, name=f"db-writer-{i}") for i in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)  # 测试卡防挂死护栏，不是性能SLA。
    assert [t.name for t in threads if t.is_alive()] == []
    assert errors == []
    assert sessions[0] is not sessions[1]
    assert connections[0] is not connections[1]
    assert commits == [100, 100]
    assert db_rows.count("quality_metrics") == 200
