"""GWT-13～17：服务层真实并发、回滚与终决原子性。"""

from __future__ import annotations

import threading
from collections import Counter

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.domain.entities import DomainError, PrincipalType, QuotaCheck, UsagePrincipal, UsageStatus
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.repositories.conftest import RepositoryRows


def _guest(rows: RepositoryRows, guest_id: str, limit: int = 7) -> UsagePrincipal:
    """插入游客并返回其可信主体。"""
    rows.insert(
        "guest_devices",
        id=guest_id,
        fingerprint_hmac=f"hmac-{guest_id}",
        used_count=0,
        reserved_count=0,
        total_limit=limit,
        policy_version="guest-v1",
    )
    return UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id=guest_id)


def _meter(factory: sessionmaker[Session]) -> UsageMeter:
    """为每次调用使用独立Session的仓储组装计量服务。"""
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    return UsageMeter(
        policy=ServerQuotaPolicy(usage_repository=usage, identity_repository=identities),
        usage_repository=usage,
        identity_repository=identities,
        settings=Settings(_env_file=None),
    )


def test_service_reserve_10_threads_three_attempts_never_oversells(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """十线程三键预占只能成功七次，失败键重试仍零写入。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1")
    barrier = threading.Barrier(10)
    lock = threading.Lock()
    outcomes: list[tuple[str, str]] = []

    def worker(index: int) -> None:
        """经服务入口连续预占三个不同幂等键。"""
        try:
            barrier.wait(timeout=30)
            for attempt in range(3):
                request_id = f"r-{index}-{attempt}"
                try:
                    _meter(auth_factory).reserve(
                        QuotaCheck(
                            principal=guest,
                            request_id=request_id,
                            task_type="generate",
                        )
                    )
                except DomainError as error:
                    outcome = error.code
                except OperationalError:
                    outcome = "OperationalError"
                else:
                    outcome = "success"
                with lock:
                    outcomes.append((request_id, outcome))
        except BaseException as error:
            with lock:
                outcomes.append((f"thread-{index}", type(error).__name__))

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    counts = Counter(result for _, result in outcomes)
    assert counts == Counter({"success": 7, "quota_exceeded": 23})
    failed = [request_id for request_id, result in outcomes if result == "quota_exceeded"]
    assert rows.rows(
        "SELECT count(*),sum(counted_requests) FROM usage_events WHERE guest_device_id='g1'"
    ) == [(7, 0)]
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(0, 7, 7)]
    assert rows.count("usage_daily") == 0
    for request_id in failed:
        with pytest.raises(DomainError) as exc_info:
            _meter(auth_factory).reserve(
                QuotaCheck(principal=guest, request_id=request_id, task_type="generate")
            )
        assert exc_info.value.code == "quota_exceeded"
    assert rows.count("usage_events") == 7


def test_reserve_fk_failure_rolls_back_all_writes(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """服务归属拒绝和仓储FK失败都不能留下游客预占计数。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1")
    meter = _meter(auth_factory)
    before_users = rows.rows("SELECT * FROM users ORDER BY id")
    with pytest.raises(DomainError) as exc_info:
        meter.reserve(
            QuotaCheck(principal=guest, request_id="service", task_type="generate"),
            session_id="missing-session",
        )
    assert exc_info.value.code == "not_found"

    from app.domain.entities import UsageReservation

    with pytest.raises(DomainError) as exc_info:
        UsageRepository(auth_factory).reserve(
            UsageReservation(
                principal=guest,
                request_id="repository",
                policy_version="guest-v1",
                session_id="missing-session",
            )
        )
    assert exc_info.value.code == "not_found"
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(0, 0, 7)]
    assert rows.count("usage_events") == rows.count("usage_daily") == 0
    assert rows.rows("SELECT * FROM users ORDER BY id") == before_users


def test_service_settle_seven_threads_twice_matches_daily(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """七键并发重复结算必须各计一次且事件汇总等于日桶。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1")
    meter = _meter(auth_factory)
    request_ids = [f"settle-{index}" for index in range(7)]
    reserved = {
        request_id: meter.reserve(
            QuotaCheck(principal=guest, request_id=request_id, task_type="generate")
        )
        for request_id in request_ids
    }
    barrier = threading.Barrier(7)
    lock = threading.Lock()
    results: list[tuple[str, str]] = []
    errors: list[str] = []

    def settle(request_id: str) -> None:
        """同一线程对自己键结算两次。"""
        try:
            barrier.wait(timeout=30)
            first = _meter(auth_factory).settle(guest, request_id, [(11, 5, 0.25)])
            second = _meter(auth_factory).settle(guest, request_id, [(11, 5, 0.25)])
            with lock:
                results.append((first.id, second.id))
        except BaseException as error:
            with lock:
                errors.append(type(error).__name__)

    threads = [threading.Thread(target=settle, args=(request_id,)) for request_id in request_ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(results) == 7 and all(first == second for first, second in results)
    assert {event.reserved_tokens for event in reserved.values()} == {0}
    assert rows.rows(
        "SELECT count(*),sum(counted_requests),sum(input_tokens),sum(output_tokens),"
        "sum(estimated_cost),sum(reserved_tokens) FROM usage_events WHERE guest_device_id='g1'"
    ) == [(7, 7, 77, 35, 1.75, 0)]
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(7, 0, 7)]
    assert rows.rows(
        "SELECT request_count,input_tokens,output_tokens,estimated_cost FROM usage_daily"
    ) == [(7, 77, 35, 1.75)]


def test_release_replay_and_invalid_terminal_transitions(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """释放可同终态重放，反向终决和无预占终决必须拒绝且零变化。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1", 3)
    meter = _meter(auth_factory)
    released = meter.reserve(
        QuotaCheck(principal=guest, request_id="released", task_type="generate")
    )
    first = meter.release(guest, "released")
    second = meter.release(guest, "released")
    assert first.id == second.id == released.id
    assert first.status is UsageStatus.RELEASED and first.counted_requests == 0
    settled = meter.reserve(QuotaCheck(principal=guest, request_id="settled", task_type="generate"))
    meter.settle(guest, "settled", [(1, 0, 0.0)])
    before = rows.rows("SELECT * FROM usage_events ORDER BY request_id")
    for operation in (
        lambda: meter.settle(guest, "released", []),
        lambda: meter.release(guest, settled.request_id),
        lambda: meter.release(guest, "missing"),
    ):
        with pytest.raises(DomainError) as exc_info:
            operation()
        assert exc_info.value.code == "invalid_usage_transition"
        assert rows.rows("SELECT * FROM usage_events ORDER BY request_id") == before
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(1, 0, 3)]
    assert rows.scalar("SELECT count(*) FROM usage_daily") == 1


def test_terminal_race_and_daily_failure_are_atomic(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """结算/释放竞争只有一方成功，真实日桶写故障须整体回滚。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1", 3)
    meter = _meter(auth_factory)
    meter.reserve(QuotaCheck(principal=guest, request_id="race", task_type="generate"))
    barrier = threading.Barrier(2)
    lock = threading.Lock()
    outcomes: list[str] = []

    def finish(kind: str) -> None:
        """让结算和释放同时争夺同一RESERVED事件。"""
        try:
            barrier.wait(timeout=30)
            if kind == "settle":
                _meter(auth_factory).settle(guest, "race", [(11, 5, 0.25)])
            else:
                _meter(auth_factory).release(guest, "race")
        except DomainError as error:
            result = error.code
        else:
            result = "success"
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=finish, args=(kind,)) for kind in ("settle", "release")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert Counter(outcomes) == Counter({"success": 1, "invalid_usage_transition": 1})
    status = rows.scalar("SELECT status FROM usage_events WHERE request_id='race'")
    assert status in {"SETTLED", "RELEASED"}
    if status == "SETTLED":
        assert rows.rows("SELECT used_count,reserved_count FROM guest_devices WHERE id='g1'") == [
            (1, 0)
        ]
        assert rows.rows(
            "SELECT request_count,input_tokens,output_tokens,estimated_cost FROM usage_daily"
        ) == [(1, 11, 5, 0.25)]
    else:
        assert rows.rows("SELECT used_count,reserved_count FROM guest_devices WHERE id='g1'") == [
            (0, 0)
        ]
        assert rows.count("usage_daily") == 0

    meter.reserve(QuotaCheck(principal=guest, request_id="fault", task_type="generate"))

    def fail_daily(
        _connection,
        _cursor,
        statement: str,
        _parameters,
        _context,
        _executemany,
    ) -> None:  # type: ignore[no-untyped-def]
        """在真实日桶INSERT执行前注入一次测试故障。"""
        if "INSERT INTO usage_daily" in statement:
            raise RuntimeError("daily-write-failed")

    event.listen(auth_db, "before_cursor_execute", fail_daily)
    try:
        with pytest.raises(RuntimeError, match="daily-write-failed"):
            meter.settle(guest, "fault", [(2, 1, 0.1)])
    finally:
        event.remove(auth_db, "before_cursor_execute", fail_daily)
    assert rows.scalar("SELECT status FROM usage_events WHERE request_id='fault'") == "RESERVED"
    expected_reserved = 1
    expected_used = 1 if status == "SETTLED" else 0
    assert rows.rows("SELECT used_count,reserved_count FROM guest_devices WHERE id='g1'") == [
        (expected_used, expected_reserved)
    ]
    retry = meter.settle(guest, "fault", [(2, 1, 0.1)])
    assert retry.status is UsageStatus.SETTLED
    assert rows.scalar("SELECT counted_requests FROM usage_events WHERE request_id='fault'") == 1
