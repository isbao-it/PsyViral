from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from app.db.models import Base
from app.db.session import create_session_factory
from app.domain.entities import JobState, JobStepResult, PipelineStep
from app.repositories.jobs import JobRepository


class FixedClock:
    """为步骤租约测试提供固定UTC时钟。"""

    def now(self) -> datetime:
        """返回稳定的测试时刻。"""
        return datetime(2026, 9, 26, tzinfo=UTC)


@pytest.fixture
def job_repository(tmp_path: Path):
    """使用隔离SQLite库构造真实任务仓储。"""
    engine = create_engine(f"sqlite:///{(tmp_path / 'jobs.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    yield JobRepository(factory, FixedClock())
    engine.dispose()


def _seed_running_job(repository, job_id: str) -> datetime:
    """创建持有有效租约的每日采集任务，返回租约令牌。"""
    from app.db.models import JobRun

    lease_until = datetime(2026, 9, 27, tzinfo=UTC)
    with repository._factory() as session:
        session.add(
            JobRun(
                id=job_id,
                job_type="DAILY_COLLECTION",
                idempotency_key=job_id,
                status="RUNNING",
                scheduled_for=datetime(2026, 9, 26, tzinfo=UTC),
                attempt=1,
                lease_until=lease_until,
                started_at=datetime(2026, 9, 26, tzinfo=UTC),
            )
        )
        session.commit()
    return lease_until


def test_repository_exposes_frozen_scheduler_contract() -> None:
    """仓储对外提供S3冻结的租约和周榜水位方法。"""
    expected = {
        "scan_due_job_ids",
        "acquire_due_lease",
        "resume_due_retry",
        "renew_lease",
        "record_step_result_if_leased",
        "read_step_checkpoint",
        "finish_if_leased",
        "max_ingested_weekly_issue_number",
    }
    assert expected <= set(dir(JobRepository))


def test_scheduler_methods_have_frozen_call_signatures() -> None:
    """七个公开仓储入口均有冻结的参数与返回注解。"""
    from inspect import signature

    expected = {
        "scan_due_job_ids": ("now", "limit"),
        "acquire_due_lease": ("job_id", "now", "lease_until", "max_attempts"),
        "resume_due_retry": ("job_id", "now", "lease_until", "max_attempts"),
        "renew_lease": ("job_id", "lease_token", "now", "new_lease_until"),
        "record_step_result_if_leased": ("result", "lease_token", "now"),
        "read_step_checkpoint": ("job_id", "step_name"),
        "finish_if_leased": (
            "job_id",
            "lease_token",
            "now",
            "state",
            "error_code",
            "error_detail",
            "retry_at",
        ),
        "max_ingested_weekly_issue_number": (),
    }
    for name, parameters in expected.items():
        method = getattr(JobRepository, name)
        assert tuple(signature(method).parameters)[1:] == parameters
        assert signature(method).return_annotation is not signature(method).empty


def test_leased_step_checkpoint_is_written_and_preserved(job_repository) -> None:
    """有租约时写入checkpoint，后续未携带checkpoint的更新必须保留原值。"""
    lease = _seed_running_job(job_repository, "checkpoint")
    payload = {"source": "weekly", "issue_number": 42}
    result = JobStepResult(
        job_id="checkpoint", step=PipelineStep.COLLECT, state=JobState.SUCCESS,
        checkpoint=payload,
    )

    assert job_repository.record_step_result_if_leased(
        result, lease, FixedClock().now()
    ) == result
    assert job_repository.read_step_checkpoint("checkpoint", "COLLECT") == payload

    without_checkpoint = JobStepResult(
        job_id="checkpoint", step=PipelineStep.COLLECT, state=JobState.SUCCESS
    )
    assert job_repository.record_step_result_if_leased(
        without_checkpoint, lease, FixedClock().now()
    ) == without_checkpoint
    assert job_repository.read_step_checkpoint("checkpoint", "COLLECT") == payload


def test_read_step_checkpoint_returns_none_when_missing(job_repository) -> None:
    """只读断点路径对不存在的任务和步骤返回None。"""
    assert job_repository.read_step_checkpoint("missing", "COLLECT") is None
    lease = _seed_running_job(job_repository, "empty-step")
    assert lease is not None
    assert job_repository.read_step_checkpoint("empty-step", "COLLECT") is None


def test_weekly_watermark_counts_only_successful_daily_collect_steps(job_repository) -> None:
    """周榜水位只读取成功的每日父任务，并忽略失败和其他来源。"""
    from app.db.models import JobRun, JobStep

    assert job_repository.max_ingested_weekly_issue_number() is None
    with job_repository._factory() as session:
        for job_id, run_status, step_status, checkpoint in (
            ("weekly-ok", "SUCCESS", "SUCCESS", {"source": "WEEKLY", "weekly_issue": 42}),
            ("weekly-failed", "FAILED", "FAILED", {"source": "WEEKLY", "weekly_issue": 99}),
            ("popular-ok", "SUCCESS", "SUCCESS", {"source": "POPULAR", "weekly_issue": 100}),
        ):
            session.add(
                JobRun(
                    id=job_id,
                    job_type="DAILY_COLLECTION",
                    idempotency_key=job_id,
                    status=run_status,
                    scheduled_for=FixedClock().now(),
                    attempt=1,
                )
            )
            session.add(
                JobStep(
                    job_id=job_id,
                    step_name="COLLECT",
                    status=step_status,
                    checkpoint_json=__import__("json").dumps(checkpoint),
                    attempt=1,
                )
            )
        session.commit()

    assert job_repository.max_ingested_weekly_issue_number() == 42
