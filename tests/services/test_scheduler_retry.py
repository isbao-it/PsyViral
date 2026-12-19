from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from app.application.pipelines import (
    execute_daily_collection,
    execute_linear_pipeline,
    is_retryable_error,
    retry_delay_seconds,
)
from app.domain.entities import DomainError, JobRun, JobState, PipelineStep


def test_retry_backoff_and_attempt_ceiling() -> None:
    assert retry_delay_seconds(1) == 30
    assert retry_delay_seconds(2) == 120
    assert retry_delay_seconds(3) is None
    assert retry_delay_seconds(4) is None


def test_retry_only_transient_errors() -> None:
    assert is_retryable_error("network_error")
    assert is_retryable_error("http_429")
    assert is_retryable_error("http_503")
    assert is_retryable_error("sqlite_busy")
    assert not is_retryable_error("bilibili_action_required")
    assert not is_retryable_error("invalid_collection_config")


def test_pipeline_records_collection_before_terminal_success() -> None:
    jobs = Mock()
    jobs.next_step_after_last_success.return_value = PipelineStep.COLLECT
    jobs.record_step_result_if_leased.return_value = object()
    jobs.finish_if_leased.return_value = JobRun(id="job-1", state=JobState.SUCCESS)
    handler = Mock()
    now = datetime(2026, 9, 26, tzinfo=UTC)
    result = execute_linear_pipeline(
        "job-1", "DAILY_COLLECTION", jobs=jobs, handler=handler,
        clock=Mock(now=Mock(return_value=now)),
        lease_token=now + timedelta(minutes=5), now=now, attempt=1, max_attempts=3,
    )
    handler.assert_called_once_with("job-1", PipelineStep.COLLECT)
    assert jobs.record_step_result_if_leased.call_count == 1
    assert result.state is JobState.SUCCESS


def test_action_required_fails_without_retry_at() -> None:
    jobs = Mock()
    jobs.next_step_after_last_success.return_value = PipelineStep.COLLECT
    jobs.finish_if_leased.return_value = JobRun(id="job-1", state=JobState.FAILED)
    handler = Mock(side_effect=DomainError("bilibili_action_required"))
    now = datetime(2026, 9, 26, tzinfo=UTC)
    execute_linear_pipeline(
        "job-1", "DAILY_COLLECTION", jobs=jobs, handler=handler,
        clock=Mock(now=Mock(return_value=now)),
        lease_token=now + timedelta(minutes=5), now=now, attempt=1, max_attempts=3,
    )
    assert jobs.finish_if_leased.call_args.args[-1] is None
    assert jobs.finish_if_leased.call_args.args[4] == "bilibili_action_required"


def test_keyword_uses_batch_report_without_inventing_bvids(monkeypatch) -> None:
    """关键词通道只取卡19计数字段，不把批次明细伪装成榜单断点。"""
    from app.agents import collection

    report = {
        "success_count": 2, "skipped_count": 1, "failed_count": 0,
        "items": [{"status": "NOT_RUN_QUOTA"}],
        "stopped_reason": "quota_exhausted",
    }
    batch = Mock(return_value=report)
    monkeypatch.setattr(collection, "collect_keyword_batch", batch)
    jobs = Mock()
    jobs.read_step_checkpoint.return_value = None
    jobs.record_step_result_if_leased.return_value = object()
    jobs.finish_if_leased.return_value = JobRun(id="daily-1", state=JobState.SUCCESS)
    now = datetime(2026, 9, 26, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    execute_daily_collection(
        "daily-1", jobs=jobs, api=Mock(), cases=Mock(), crawler=Mock(), clock=clock,
        analysis_handler=Mock(return_value=None),
        lease_token=now + timedelta(minutes=5), now=now, max_attempts=3,
        candidates=(), keywords=("心理学",),
    )
    checkpoint = jobs.record_step_result_if_leased.call_args.args[0].checkpoint
    assert checkpoint["source"] == "KEYWORD"
    assert checkpoint["candidates"] == []
    assert checkpoint["processed"] == []
    assert checkpoint["counts"] == {
        "success": 2, "skipped": 1, "failed": 0, "not_run_quota": 1,
    }
    batch.assert_called_once()
