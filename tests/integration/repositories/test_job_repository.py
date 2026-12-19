"""M-06任务仓储的租约竞争与固定步骤游标测试。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import DomainError, JobState, JobStepResult, PipelineStep
from app.repositories import JobRepository
from tests.integration.repositories.conftest import FixedClock, RepositoryRows


def _seed_job(rows: RepositoryRows, job_id: str, lease_until: datetime | None) -> None:
    """插入一个可参与租约或步骤测试的RUNNING任务。"""
    rows.insert(
        "job_runs",
        id=job_id,
        job_type="WEEKLY",
        idempotency_key=f"key-{job_id}",
        status="RUNNING",
        scheduled_for=datetime(2026, 9, 15, tzinfo=UTC),
        attempt=1,
        lease_until=lease_until,
    )


def test_job_lease_compare_and_swap_has_one_winner(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """两个独立连接竞租过期任务时必须一胜一负。"""
    _seed_job(repository_rows, "expired", fixed_clock.now() - timedelta(seconds=1))
    _seed_job(repository_rows, "active", fixed_clock.now() + timedelta(minutes=5))
    barrier = Barrier(2)

    def acquire(lease_until: datetime) -> tuple[str, object]:
        repository = JobRepository(repository_factory, fixed_clock)
        barrier.wait()
        try:
            return ("ok", repository.acquire_lease("expired", lease_until))
        except DomainError as error:
            return (error.code, error)

    leases = [fixed_clock.now() + timedelta(minutes=10 + index) for index in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(acquire, leases))

    assert [status for status, _ in results].count("ok") == 1
    assert [status for status, _ in results].count("lease_conflict") == 1
    winner = next(value for status, value in results if status == "ok")
    assert (
        repository_rows.scalar("SELECT lease_until FROM job_runs WHERE id='expired'")
        == winner.lease_until.isoformat()
    )

    before = repository_rows.rows("SELECT status, lease_until FROM job_runs WHERE id='active'")
    with pytest.raises(DomainError) as exc_info:
        JobRepository(repository_factory, fixed_clock).acquire_lease(
            "active", fixed_clock.now() + timedelta(minutes=20)
        )
    assert exc_info.value.code == "lease_conflict"
    assert (
        repository_rows.rows("SELECT status, lease_until FROM job_runs WHERE id='active'") == before
    )


def test_job_step_result_and_resume_cursor_follow_enum_order(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """步骤结果按复合键覆盖，续跑只跟随最后一个成功步骤。"""
    _seed_job(repository_rows, "none", None)
    _seed_job(repository_rows, "partial", None)
    _seed_job(repository_rows, "complete", None)
    repository = JobRepository(repository_factory, fixed_clock)

    assert repository.next_step_after_last_success("none") is PipelineStep.COLLECT
    for step in (PipelineStep.COLLECT, PipelineStep.TRANSCRIPT, PipelineStep.ANALYZE):
        returned = repository.record_step_result(
            JobStepResult(job_id="partial", step=step, state=JobState.SUCCESS)
        )
        assert returned == JobStepResult(job_id="partial", step=step, state=JobState.SUCCESS)
    repository.record_step_result(
        JobStepResult(job_id="partial", step=PipelineStep.EXTRACT, state=JobState.FAILED)
    )
    assert repository.next_step_after_last_success("partial") is PipelineStep.EXTRACT

    for step in PipelineStep:
        repository.record_step_result(
            JobStepResult(job_id="complete", step=step, state=JobState.SUCCESS)
        )
    repository.record_step_result(
        JobStepResult(job_id="complete", step=PipelineStep.COLLECT, state=JobState.SUCCESS)
    )
    assert repository.next_step_after_last_success("complete") is None
    assert (
        repository_rows.scalar(
            "SELECT count(*) FROM job_steps WHERE job_id='complete' AND step_name='COLLECT'"
        )
        == 1
    )


def test_finish_accepts_terminal_state_and_hides_original_text(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """??????????????????????"""
    _seed_job(repository_rows, "finish", None)
    repository = JobRepository(repository_factory, fixed_clock)
    finished = repository.finish(
        "finish", JobState.FAILED, "invalid_external_content", "secret raw response body"
    )
    assert finished.state is JobState.FAILED
    assert repository_rows.rows(
        "SELECT status,error_code,error_detail FROM job_runs WHERE id='finish'"
    ) == [("FAILED", "invalid_external_content", "\u91c7\u96c6\u4efb\u52a1\u5931\u8d25")]
    with pytest.raises(DomainError) as exc_info:
        repository.finish("finish", JobState.RESUMED, "secret", "secret raw response body")
    assert exc_info.value.code == "invalid_job_state_transition"
