"""GWT-18～19：0003真实主体幂等作用域。"""

from __future__ import annotations

import threading
import traceback

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.domain.entities import PrincipalType, QuotaCheck, UsagePrincipal
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.repositories.conftest import RepositoryRows


def _meter(factory: sessionmaker[Session]) -> UsageMeter:
    """组装真实身份/用量仓储与04b服务。"""
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    return UsageMeter(
        policy=ServerQuotaPolicy(usage_repository=usage, identity_repository=identities),
        usage_repository=usage,
        identity_repository=identities,
        settings=Settings(_env_file=None),
    )


def _guest(rows: RepositoryRows, guest_id: str, limit: int = 5) -> UsagePrincipal:
    """插入游客并返回可信主体。"""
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


def test_all_real_principals_can_reuse_request_id(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """两个用户、两个游客与SYSTEM可复用同一键且只命中自己。"""
    rows = RepositoryRows(auth_db)
    for user_id in ("u1", "u2"):
        rows.user(user_id)
    principals = [
        UsagePrincipal(principal_type=PrincipalType.USER, user_id="u1"),
        UsagePrincipal(principal_type=PrincipalType.USER, user_id="u2"),
        _guest(rows, "g1"),
        _guest(rows, "g2"),
        UsagePrincipal(principal_type=PrincipalType.SYSTEM),
    ]
    meter = _meter(auth_factory)
    events = [
        meter.reserve(QuotaCheck(principal=principal, request_id="same", task_type="generate"))
        for principal in principals
    ]
    assert len({event.id for event in events}) == 5
    for principal, original in zip(principals, events, strict=True):
        assert (
            meter.reserve(
                QuotaCheck(principal=principal, request_id="same", task_type="generate")
            ).id
            == original.id
        )
    assert rows.count("usage_events") == 5
    with auth_db.connect() as connection:
        indexes = {
            row[1]: (row[2], row[4])
            for row in connection.exec_driver_sql("PRAGMA index_list('usage_events')").all()
            if row[1].startswith("uq_usage_events")
        }
        assert set(indexes) == {
            "uq_usage_events_user_id_request_id",
            "uq_usage_events_guest_device_id_request_id",
            "uq_usage_events_request_id",
        }
        assert all(unique == 1 and partial == 1 for unique, partial in indexes.values())
    assert (
        UsageRepository(auth_factory).get_by_request_id(
            UsagePrincipal(principal_type=PrincipalType.USER, user_id="u1"), "missing"
        )
        is None
    )


def test_same_guest_same_key_ten_threads_returns_one_event(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """同一游客同键十线程必须全部成功并返回唯一事件。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1", 1)
    barrier = threading.Barrier(10)
    lock = threading.Lock()
    event_ids: list[str] = []
    errors: list[str] = []

    def reserve() -> None:
        """每线程以独立仓储实例争用同一幂等键。"""
        try:
            barrier.wait(timeout=30)
            result = _meter(auth_factory).reserve(
                QuotaCheck(principal=guest, request_id="same", task_type="generate")
            )
        except BaseException as error:
            with lock:
                errors.append(type(error).__name__)
        else:
            with lock:
                event_ids.append(result.id)

    threads = [threading.Thread(target=reserve) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert len(event_ids) == 10 and len(set(event_ids)) == 1
    assert rows.rows(
        "SELECT count(*),min(status),max(status) FROM usage_events WHERE request_id='same'"
    ) == [(1, "RESERVED", "RESERVED")]
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(0, 1, 1)]
    assert rows.count("usage_daily") == 0


@pytest.mark.parametrize("thread_count", [20, 30])
@pytest.mark.parametrize("principal_type", list(PrincipalType))
def test_same_key_stress_preserves_traceback(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
    thread_count: int,
    principal_type: PrincipalType,
) -> None:
    """真实线程加压三类主体；失败保留完整调用栈，成功只写一行事件。"""
    rows = RepositoryRows(auth_db)
    if principal_type is PrincipalType.GUEST:
        principal = _guest(rows, "stress-guest", 1)
    elif principal_type is PrincipalType.USER:
        rows.user("stress-user")
        principal = UsagePrincipal(principal_type=principal_type, user_id="stress-user")
    else:
        principal = UsagePrincipal(principal_type=principal_type)
    # 为什么：20/30线程来自本次残余竞态复核要求，高于原GWT-19的10线程，且不改旧断言。
    barrier = threading.Barrier(thread_count)
    lock = threading.Lock()
    event_ids: list[str] = []
    errors: list[str] = []

    def reserve() -> None:
        """独立服务实例争用同键，保存异常链而非仅保存异常类名。"""
        try:
            barrier.wait(timeout=30)
            result = _meter(auth_factory).reserve(
                QuotaCheck(principal=principal, request_id="stress", task_type="generate")
            )
        except BaseException:
            with lock:
                errors.append(traceback.format_exc())
        else:
            with lock:
                event_ids.append(result.id)

    threads = [threading.Thread(target=reserve) for _ in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == [], "\n".join(errors)
    assert len(event_ids) == thread_count and len(set(event_ids)) == 1
    assert rows.rows(
        "SELECT count(*),min(status),max(status),sum(counted_requests) FROM usage_events"
    ) == [(1, "RESERVED", "RESERVED", 0)]
    if principal_type is PrincipalType.GUEST:
        assert rows.rows("SELECT used_count,reserved_count,total_limit FROM guest_devices") == [
            (0, 1, 1)
        ]
    assert rows.count("usage_daily") == 0
