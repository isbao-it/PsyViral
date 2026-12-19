"""M-05真实主体用量的并发预占、结算、释放与幂等作用域。"""

from __future__ import annotations

import threading
from collections import Counter
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import (
    DomainError,
    PrincipalType,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
)
from app.repositories import UsageRepository


def _guest(rows: Any, guest_id: str, limit: int) -> None:
    """插入带指定总限额的游客设备。"""
    rows.insert(
        "guest_devices",
        id=guest_id,
        fingerprint_hmac=f"hmac-{guest_id}",
        used_count=0,
        reserved_count=0,
        total_limit=limit,
        policy_version="usage-v1",
    )


def _reservation(principal: UsagePrincipal, request_id: str) -> UsageReservation:
    """构造固定策略版本的预占命令。"""
    return UsageReservation(
        principal=principal,
        request_id=request_id,
        policy_version="usage-v1",
        reserved_tokens=16,
    )


def test_guest_reserve_10_threads_three_attempts_never_oversells(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
) -> None:
    """10线程共30个真连接请求只能预占7次，失败键及重试均零落库。"""
    _guest(repository_rows, "g1", 7)
    principal = UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="g1")
    barrier = threading.Barrier(10)
    lock = threading.Lock()
    outcomes: list[tuple[str, str]] = []

    def reserve(worker: int) -> None:
        """每个线程以自己的Session连续提交三个唯一请求。"""
        try:
            barrier.wait(timeout=30)
            for attempt in range(3):
                request_id = f"request-{worker}-{attempt}"
                try:
                    UsageRepository(repository_factory).reserve(_reservation(principal, request_id))
                except DomainError as error:
                    outcome = (request_id, error.code)
                except OperationalError:
                    outcome = (request_id, "OperationalError")
                else:
                    outcome = (request_id, "success")
                with lock:
                    outcomes.append(outcome)
        except BaseException as error:
            with lock:
                outcomes.append((f"thread-{worker}", type(error).__name__))

    threads = [threading.Thread(target=reserve, args=(worker,)) for worker in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    counts = Counter(outcome for _, outcome in outcomes)
    assert counts == Counter({"success": 7, "quota_exceeded": 23})
    assert counts["OperationalError"] == 0
    failed_keys = [request_id for request_id, outcome in outcomes if outcome == "quota_exceeded"]
    assert repository_rows.count("usage_events") == 7
    assert (
        repository_rows.rows("SELECT status,counted_requests FROM usage_events ORDER BY id")
        == [("RESERVED", 0)] * 7
    )
    assert repository_rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(0, 7, 7)]
    for request_id in failed_keys:
        assert (
            repository_rows.scalar(
                "SELECT count(*) FROM usage_events WHERE request_id=:request_id",
                request_id=request_id,
            )
            == 0
        )
        try:
            UsageRepository(repository_factory).reserve(_reservation(principal, request_id))
        except DomainError as error:
            assert error.code == "quota_exceeded"
        else:
            raise AssertionError("额度已满的失败键重试不得成功")
    assert repository_rows.count("usage_events") == 7
    assert repository_rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(0, 7, 7)]


def test_usage_idempotent_settle_release_and_principal_scope(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
) -> None:
    """结算只计一次，释放幂等，三类主体按真实ID隔离同一请求号。"""
    repository_rows.user("u1")
    repository_rows.user("u2")
    _guest(repository_rows, "g1", 7)
    _guest(repository_rows, "g2", 1)
    g1 = UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="g1")
    g2 = UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="g2")
    repository = UsageRepository(repository_factory)
    settled_keys = [f"settle-{index}" for index in range(7)]
    reserved = [repository.reserve(_reservation(g1, key)) for key in settled_keys]
    assert repository.reserve(_reservation(g1, settled_keys[0])).id == reserved[0].id

    barrier = threading.Barrier(7)
    lock = threading.Lock()
    settlement_ids: list[tuple[str, str, str]] = []
    errors: list[BaseException] = []

    def settle(request_id: str) -> None:
        """每线程对自己的键连续结算两次以验证幂等。"""
        try:
            barrier.wait(timeout=30)
            request = UsageSettlement(
                principal=g1,
                request_id=request_id,
                business_date="2026-09-15",
                input_tokens=11,
                output_tokens=5,
                estimated_cost=0.25,
            )
            first = UsageRepository(repository_factory).settle(request)
            second = UsageRepository(repository_factory).settle(request)
            with lock:
                settlement_ids.append((request_id, first.id, second.id))
        except BaseException as error:
            with lock:
                errors.append(error)

    threads = [threading.Thread(target=settle, args=(key,)) for key in settled_keys]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(settlement_ids) == 7
    assert all(first == second for _, first, second in settlement_ids)
    assert repository_rows.rows(
        "SELECT count(*),sum(counted_requests),sum(input_tokens),sum(output_tokens) "
        "FROM usage_events WHERE guest_device_id='g1'"
    ) == [(7, 7, 77, 35)]
    assert repository_rows.rows(
        "SELECT used_count,reserved_count FROM guest_devices WHERE id='g1'"
    ) == [(7, 0)]
    assert repository_rows.rows(
        "SELECT request_count,input_tokens,output_tokens FROM usage_daily "
        "WHERE principal_type='GUEST' AND principal_id='g1' AND business_date='2026-09-15'"
    ) == [(7, 77, 35)]

    released = repository.reserve(_reservation(g2, "release"))
    assert repository.release(g2, "release").id == released.id
    assert repository.release(g2, "release").id == released.id
    assert repository_rows.rows(
        "SELECT used_count,reserved_count FROM guest_devices WHERE id='g2'"
    ) == [(0, 0)]

    with repository_db.begin() as connection:
        connection.execute(text("UPDATE guest_devices SET total_limit=20 WHERE id IN ('g1','g2')"))
    u1 = UsagePrincipal(principal_type=PrincipalType.USER, user_id="u1")
    u2 = UsagePrincipal(principal_type=PrincipalType.USER, user_id="u2")
    system = UsagePrincipal(principal_type=PrincipalType.SYSTEM)

    u1_event = repository.reserve(_reservation(u1, "same-user"))
    assert repository.reserve(_reservation(u1, "same-user")).id == u1_event.id
    assert repository.get_by_request_id(u2, "same-user") is None
    u2_event = repository.reserve(_reservation(u2, "same-user"))
    assert u2_event.id != u1_event.id

    g1_event = repository.reserve(_reservation(g1, "same-guest"))
    assert repository.reserve(_reservation(g1, "same-guest")).id == g1_event.id
    assert repository.get_by_request_id(g2, "same-guest") is None
    g2_event = repository.reserve(_reservation(g2, "same-guest"))
    assert g2_event.id != g1_event.id

    user_shared = repository.reserve(_reservation(u1, "shared"))
    guest_shared = repository.reserve(_reservation(g1, "shared"))
    assert user_shared.id != guest_shared.id
    system_event = repository.reserve(_reservation(system, "system-key"))
    assert repository.reserve(_reservation(system, "system-key")).id == system_event.id

    user_settled = repository.settle(
        UsageSettlement(
            principal=u1,
            request_id="shared",
            business_date="2026-09-15",
            input_tokens=2,
            output_tokens=1,
        )
    )
    system_settled = repository.settle(
        UsageSettlement(
            principal=system,
            request_id="system-key",
            business_date="2026-09-15",
            input_tokens=3,
            output_tokens=1,
        )
    )
    assert user_settled.status.value == system_settled.status.value == "SETTLED"
    with pytest.raises(DomainError, match="invalid_usage_transition"):
        repository.release(u1, "shared")
    with pytest.raises(DomainError, match="invalid_usage_transition"):
        repository.settle(
            UsageSettlement(
                principal=g2,
                request_id="release",
                business_date="2026-09-15",
            )
        )
    missing_user = UsagePrincipal(principal_type=PrincipalType.USER, user_id="missing")
    with pytest.raises(DomainError, match="not_found"):
        repository.reserve(_reservation(missing_user, "missing-parent"))

    for values in (
        {"principal_type": PrincipalType.USER},
        {"principal_type": PrincipalType.USER, "user_id": "u1", "guest_device_id": "g1"},
        {"principal_type": PrincipalType.GUEST},
        {"principal_type": PrincipalType.SYSTEM, "user_id": "u1"},
    ):
        with pytest.raises(ValueError, match="principal_mismatch"):
            UsagePrincipal(**values)

    assert repository_rows.rows(
        "SELECT principal_type,count(*) FROM usage_events "
        "WHERE request_id IN ('same-user','same-guest','shared','system-key') "
        "GROUP BY principal_type ORDER BY principal_type"
    ) == [("GUEST", 3), ("SYSTEM", 1), ("USER", 3)]


def test_same_principal_same_request_id_concurrency_is_idempotent(
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
) -> None:
    """GUEST、USER与SYSTEM十线程同键都返回各自主体的唯一事件。"""
    repository_rows.user("same-u1")
    _guest(repository_rows, "same-g1", 1)
    principals = (
        UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="same-g1"),
        UsagePrincipal(principal_type=PrincipalType.USER, user_id="same-u1"),
        UsagePrincipal(principal_type=PrincipalType.SYSTEM),
    )

    for principal in principals:
        barrier = threading.Barrier(10)
        lock = threading.Lock()
        event_ids: list[str] = []
        errors: list[str] = []

        def reserve(
            principal: UsagePrincipal = principal,
            barrier: threading.Barrier = barrier,
            lock: Any = lock,
            event_ids: list[str] = event_ids,
            errors: list[str] = errors,
        ) -> None:
            """以独立仓储Session争用当前主体的同一幂等键。"""
            try:
                barrier.wait(timeout=30)
                event = UsageRepository(repository_factory).reserve(
                    _reservation(principal, "same-concurrent-request")
                )
            except BaseException as error:
                code = error.code if isinstance(error, DomainError) else type(error).__name__
                with lock:
                    errors.append(code)
            else:
                with lock:
                    event_ids.append(event.id)

        threads = [threading.Thread(target=reserve) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert not any(thread.is_alive() for thread in threads)
        assert errors == []
        assert len(event_ids) == 10
        assert len(set(event_ids)) == 1

    assert repository_rows.rows(
        "SELECT principal_type,count(*),sum(counted_requests) FROM usage_events "
        "WHERE request_id='same-concurrent-request' "
        "GROUP BY principal_type ORDER BY principal_type"
    ) == [("GUEST", 1, 0), ("SYSTEM", 1, 0), ("USER", 1, 0)]
    assert repository_rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='same-g1'"
    ) == [(0, 1, 1)]
    assert repository_rows.count("usage_daily") == 0


@pytest.mark.parametrize("principal_type", list(PrincipalType))
def test_same_key_waits_for_sqlite_writer_commit(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    principal_type: PrincipalType,
) -> None:
    """真事务持锁超过旧轮询窗口，败方仍须重放且不重复占额。"""
    import traceback

    from sqlalchemy import event

    if principal_type is PrincipalType.GUEST:
        _guest(repository_rows, "delayed-guest", 1)
        principal = UsagePrincipal(principal_type=principal_type, guest_device_id="delayed-guest")
    elif principal_type is PrincipalType.USER:
        repository_rows.user("delayed-user")
        principal = UsagePrincipal(principal_type=principal_type, user_id="delayed-user")
    else:
        principal = UsagePrincipal(principal_type=principal_type)
    inserted = threading.Event()
    attempted = threading.Event()
    allow_commit = threading.Event()
    finished = threading.Event()
    event_ids: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def before_execute(
        connection: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        """只观察败方进入真实写语句，不替换SQLite执行。"""
        if threading.current_thread().name == "delayed-loser" and statement.startswith(
            ("UPDATE guest_devices", "INSERT INTO usage_events")
        ):
            attempted.set()

    def after_execute(
        connection: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        """赢家已经真插入但未提交时暂停，保持数据库写锁。"""
        if threading.current_thread().name == "delayed-winner" and statement.startswith(
            "INSERT INTO usage_events"
        ):
            inserted.set()
            assert allow_commit.wait(timeout=30)

    def reserve() -> None:
        """每线程独立Session调用仓储，保留失败调用栈。"""
        try:
            result = UsageRepository(repository_factory).reserve(_reservation(principal, "delayed"))
            with lock:
                event_ids.append(result.id)
        except BaseException:
            with lock:
                errors.append(traceback.format_exc())
        finally:
            if threading.current_thread().name == "delayed-loser":
                finished.set()

    event.listen(repository_db, "before_cursor_execute", before_execute)
    event.listen(repository_db, "after_cursor_execute", after_execute)
    winner = threading.Thread(target=reserve, name="delayed-winner")
    loser = threading.Thread(target=reserve, name="delayed-loser")
    winner.start()
    try:
        assert inserted.wait(timeout=30)
        loser.start()
        assert attempted.wait(timeout=30)
        # 为什么：350ms超过旧250ms轮询上限；败方此时应阻塞在SQLite写锁，而非提前判超限。
        assert not finished.wait(timeout=0.35)
    finally:
        allow_commit.set()
        winner.join(timeout=30)
        if loser.ident is not None:
            loser.join(timeout=30)
        event.remove(repository_db, "before_cursor_execute", before_execute)
        event.remove(repository_db, "after_cursor_execute", after_execute)
    assert not winner.is_alive() and not loser.is_alive()
    assert errors == [], "\n".join(errors)
    assert len(event_ids) == 2 and len(set(event_ids)) == 1
    assert repository_rows.count("usage_events") == 1
    assert repository_rows.count("usage_daily") == 0
    if principal_type is PrincipalType.GUEST:
        assert repository_rows.rows(
            "SELECT used_count,reserved_count,total_limit FROM guest_devices"
        ) == [(0, 1, 1)]
        with pytest.raises(DomainError) as error:
            UsageRepository(repository_factory).reserve(_reservation(principal, "new-key"))
        assert error.value.code == "quota_exceeded"
        assert repository_rows.count("usage_events") == 1
        assert repository_rows.rows(
            "SELECT used_count,reserved_count,total_limit FROM guest_devices"
        ) == [(0, 1, 1)]
