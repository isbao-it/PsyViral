"""GWT-20～22：token汇总、失败终决与上海业务日。"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.models import UsageEvent as UsageEventRow
from app.domain.entities import DomainError, PrincipalType, QuotaCheck, UsagePrincipal, UsageStatus
from app.repositories.identity import IdentityRepository
from app.repositories.usage import UsageRepository
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.repositories.conftest import RepositoryRows


def _meter(factory: sessionmaker[Session]) -> UsageMeter:
    """组装固定上海业务日的计量服务。"""
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    return UsageMeter(
        policy=ServerQuotaPolicy(usage_repository=usage, identity_repository=identities),
        usage_repository=usage,
        identity_repository=identities,
        settings=Settings(_env_file=None, quota_business_timezone="Asia/Shanghai"),
    )


def _guest(rows: RepositoryRows, guest_id: str, limit: int = 20) -> UsagePrincipal:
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


def _snapshot(rows: RepositoryRows) -> tuple[list[tuple[object, ...]], list[tuple[object, ...]]]:
    """读取事件与日桶完整业务快照。"""
    return (
        rows.rows("SELECT * FROM usage_events ORDER BY id"),
        rows.rows("SELECT * FROM usage_daily ORDER BY principal_type,principal_id,business_date"),
    )


def test_attempt_tokens_sum_once_and_invalid_inputs_write_nothing(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """可信attempts只汇总一次，非法token/成本在写库前拒绝。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1")
    meter = _meter(auth_factory)
    meter.reserve(QuotaCheck(principal=guest, request_id="valid", task_type="generate"))
    settled = meter.settle(guest, "valid", [(11, 5, 0.25), (7, 3, 0.125)])
    replay = meter.settle(guest, "valid", [(999, 999, 999.0)])
    assert replay.id == settled.id
    assert (settled.counted_requests, settled.input_tokens, settled.output_tokens) == (1, 18, 8)
    assert settled.estimated_cost == pytest.approx(0.375)
    assert rows.rows(
        "SELECT request_count,input_tokens,output_tokens,estimated_cost FROM usage_daily"
    ) == [(1, 18, 8, 0.375)]

    invalid_attempts = [
        [(-1, 0, 0.0)],
        [(1.5, 0, 0.0)],
        [(0, -1, 0.0)],
        [(0, 1.5, 0.0)],
        [(0, 0, -0.1)],
        [(0, 0, math.nan)],
        [(0, 0, math.inf)],
    ]
    for index, attempts in enumerate(invalid_attempts):
        request_id = f"invalid-{index}"
        meter.reserve(QuotaCheck(principal=guest, request_id=request_id, task_type="generate"))
        before = _snapshot(rows)
        with pytest.raises(DomainError) as exc_info:
            meter.settle(guest, request_id, attempts)  # type: ignore[arg-type]
        assert exc_info.value.code == "invalid_usage_input"
        assert _snapshot(rows) == before


def test_failed_generation_follows_approved_counting_rule(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """调用前失败释放，Provider已调用且不能证零消耗时必须计一次。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1")
    meter = _meter(auth_factory)
    for request_id in ("before", "known", "unknown", "zero"):
        meter.reserve(QuotaCheck(principal=guest, request_id=request_id, task_type="generate"))

    before = meter.finalize_failure(guest, "before", provider_called=False)
    known = meter.finalize_failure(
        guest,
        "known",
        provider_called=True,
        attempts=[(11, 0, 0.25)],
    )
    unknown = meter.finalize_failure(guest, "unknown", provider_called=True)
    zero = meter.finalize_failure(
        guest,
        "zero",
        provider_called=True,
        attempts=[(0, 0, 0.0)],
    )
    assert before.status is UsageStatus.RELEASED and before.counted_requests == 0
    assert all(event.status is UsageStatus.SETTLED for event in (known, unknown, zero))
    assert all(event.counted_requests == 1 for event in (known, unknown, zero))
    assert (known.input_tokens, known.output_tokens, known.estimated_cost) == (11, 0, 0.25)
    assert (unknown.input_tokens, unknown.output_tokens, unknown.estimated_cost) == (0, 0, 0)
    assert meter.finalize_failure(guest, "unknown", provider_called=True).id == unknown.id
    assert rows.rows(
        "SELECT used_count,reserved_count,total_limit FROM guest_devices WHERE id='g1'"
    ) == [(3, 0, 20)]
    assert rows.rows(
        "SELECT request_count,input_tokens,output_tokens,estimated_cost FROM usage_daily"
    ) == [(3, 11, 0, 0.25)]


def test_business_date_exact_boundary_and_cross_midnight_replay(
    auth_db: Engine,
    auth_factory: sessionmaker[Session],
) -> None:
    """业务日只按预占持久化UTC时点转上海日期，重试重放不漂移。"""
    rows = RepositoryRows(auth_db)
    guest = _guest(rows, "g1")
    meter = _meter(auth_factory)
    boundaries = {
        "a": datetime(2026, 9, 16, 15, 59, 59, tzinfo=UTC),
        "b": datetime(2026, 9, 16, 16, 0, 0, tzinfo=UTC),
        "c": datetime(2026, 9, 16, 23, 59, 59, tzinfo=UTC),
        "d": datetime(2026, 9, 17, 0, 0, 0, tzinfo=UTC),
    }
    for request_id, created_at in boundaries.items():
        meter.reserve(QuotaCheck(principal=guest, request_id=request_id, task_type="generate"))
        with auth_db.begin() as connection:
            connection.execute(
                update(UsageEventRow)
                .where(UsageEventRow.request_id == request_id)
                .values(created_at=created_at)
            )
        meter.settle(guest, request_id, [(1, 0, 0.0)])

    assert rows.rows(
        "SELECT business_date,request_count FROM usage_daily ORDER BY business_date"
    ) == [("2026-09-16", 1), ("2026-09-17", 3)]
    before = rows.rows("SELECT * FROM usage_daily ORDER BY business_date")
    assert meter.settle(guest, "a", [(999, 999, 999.0)]).id
    assert rows.rows("SELECT * FROM usage_daily ORDER BY business_date") == before
    assert rows.rows("SELECT request_id,created_at FROM usage_events ORDER BY request_id") == [
        (request_id, created_at.isoformat())
        for request_id, created_at in sorted(boundaries.items())
    ]

    # 为什么：独立SYSTEM事件经UTCDateTime写入后跨过上海零点，证明服务只读取
    # 预占事件持久化created_at，而不是结算时刻、机器时区或游客日桶推断日期。
    system = UsagePrincipal(principal_type=PrincipalType.SYSTEM)
    proof_created_at = datetime(2026, 9, 18, 16, 0, 0, tzinfo=UTC)
    meter.reserve(QuotaCheck(principal=system, request_id="core-proof", task_type="generate"))
    with auth_db.begin() as connection:
        connection.execute(
            update(UsageEventRow)
            .where(UsageEventRow.request_id == "core-proof")
            .values(created_at=proof_created_at)
        )
    proof = meter.settle(system, "core-proof", [(1, 0, 0.0)])
    assert proof.created_at == proof_created_at
    assert rows.rows(
        "SELECT business_date,request_count FROM usage_daily "
        "WHERE principal_type='SYSTEM' AND principal_id='SYSTEM'"
    ) == [("2026-09-19", 1)]
