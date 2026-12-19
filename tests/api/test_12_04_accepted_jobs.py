"""12-04：任务受理、回放与持久态投影。"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.db import models
from app.db.session import create_session_factory
from app.repositories.api import ApiReadRepository
from tests.api._support import ApiHarness, job_request


def test_job_acceptance_uses_running_storage_and_replays(migrated_db) -> None:
    """202的QUEUED不入库，同键同载荷只保留一个RUNNING任务。"""
    repository = ApiReadRepository(create_session_factory(migrated_db))
    now = datetime(2026, 9, 18, 8, 0, tzinfo=UTC)
    first, replayed = repository.accept_job(
        job_type="DAILY_COLLECTION",
        idempotency_key="daily-collection:2026-09-18",
        payload_hash="a" * 64,
        scheduled_for=now,
        step_name="COLLECT",
    )
    second, second_replayed = repository.accept_job(
        job_type="DAILY_COLLECTION",
        idempotency_key="daily-collection:2026-09-18",
        payload_hash="a" * 64,
        scheduled_for=now,
        step_name="COLLECT",
    )
    assert replayed is False
    assert second_replayed is True
    assert first["job_id"] == second["job_id"]
    assert repository.get_job(first["job_id"])["state"] == "RUNNING"
    assert "QUEUED" not in repr(repository.get_job(first["job_id"]))


@pytest.mark.parametrize("kind", ["collection", "daily", "weekly", "analysis"])
def test_four_http_acceptances_and_exact_replay(api: ApiHarness, kind: str) -> None:
    """四入口真实落库，HTTP队列投影和数据库权威状态互不混淆。"""
    path, payload, key, _ = job_request(api, kind)
    headers = {**api.headers, "Idempotency-Key": key}
    first = api.client.post(path, json=payload, headers=headers)
    assert first.status_code == 202, first.text
    body = first.json()
    assert set(body) == {"job_id", "status", "replayed", "accepted_at"}
    assert body["status"] == "QUEUED" and body["replayed"] is False
    counts = api.counts()
    replay = api.client.post(path, json=payload, headers=headers)
    assert replay.status_code == 202
    assert replay.json() == {**body, "replayed": True}
    assert api.counts() == counts
    response = api.client.get(f"/api/v1/jobs/{body['job_id']}")
    assert response.status_code == 200
    job = response.json()
    assert job["state"] == "RUNNING" and job["started_at"] is None
    assert len(job["steps"]) == 1
    assert job["steps"][0] == {
        "name": {"analysis": "ANALYZE", "weekly": "EXTRACT"}.get(kind, "COLLECT"),
        "state": "RUNNING",
        "attempt": 1,
        "started_at": None,
        "finished_at": None,
    }
    assert job["error"] is None
    with api.engine.connect() as connection:
        for model in (models.JobRun, models.JobStep):
            assert set(connection.scalars(select(model.status))) <= {
                "RUNNING",
                "SUCCESS",
                "FAILED",
                "RESUMED",
            }
    if kind == "weekly":
        page = api.client.get(f"/api/v1/jobs/{body['job_id']}/inputs?limit=1")
        assert page.status_code == 200
        assert page.json() == {"items": [], "next_cursor": None}


def test_failed_weekly_job_exposes_only_public_error(api: ApiHarness) -> None:
    """用生产周仓储终决FAILED，API只能返回公开错误和安全步骤。"""
    from app.domain.entities import JobState, JobStepResult, PipelineStep, WeeklyLexiconCommand
    from app.repositories.weekly_lexicon import WeeklyLexiconRepository

    repository = WeeklyLexiconRepository(create_session_factory(api.engine))
    command = WeeklyLexiconCommand(
        week_start=datetime(2026, 9, 14, tzinfo=UTC), week_end=datetime(2026, 9, 21, tzinfo=UTC)
    )
    run = repository.start_or_get_run(command, "weekly-lexicon:2026-09-14:lexicon-v1", "a" * 64)
    repository.record_weekly_step(
        JobStepResult(job_id=run.job_id, step=PipelineStep.EXTRACT, state=JobState.FAILED)
    )
    repository.finish_run(run.run_id, JobState.FAILED, "analysis_generation_failed")
    response = api.client.get(f"/api/v1/jobs/{run.job_id}")
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "FAILED"
    assert response.json()["error"] == {
        "code": "analysis_generation_failed",
        "message": "任务执行失败",
        "details": {},
    }
    assert response.json()["steps"][0]["state"] == "FAILED"
    assert all(
        word not in response.text
        for word in ("error_detail", "checkpoint", "rules_hash", "input_json")
    )
