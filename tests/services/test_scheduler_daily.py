import json
import re
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import SecretStr, ValidationError

from app.application.pipelines import discover_daily_candidates
from app.core.config import Settings
from app.scheduler.main import (
    build_scheduler,
    daily_idempotency_key,
    enqueue_daily_if_enabled,
    next_scheduled_daily_run,
    poll_due_jobs,
    should_enqueue_after_startup,
)


def test_daily_defaults_and_bounds() -> None:
    settings = Settings(_env_file=None)
    assert settings.bilibili_daily_enabled is False
    assert settings.scheduler_poll_seconds == 5
    assert settings.scheduler_lease_seconds == 300
    assert settings.scheduler_max_attempts == 3
    strings = Settings(
        _env_file=None, scheduler_poll_seconds="5", scheduler_lease_seconds="300",
        scheduler_max_attempts="3",
    )
    assert (strings.scheduler_poll_seconds, strings.scheduler_lease_seconds,
            strings.scheduler_max_attempts) == (5, 300, 3)
    for field, value in (
        ("scheduler_poll_seconds", 0),
        ("scheduler_poll_seconds", 61),
        ("scheduler_lease_seconds", 119),
        ("scheduler_lease_seconds", 901),
        ("scheduler_max_attempts", 0),
        ("scheduler_max_attempts", 6),
        ("scheduler_poll_seconds", True),
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})


def test_scheduler_settings_accept_environment_strings(monkeypatch) -> None:
    """模拟 Windows 环境变量文本，确保三个调度阈值能用于真实启动。"""
    monkeypatch.setenv("SCHEDULER_POLL_SECONDS", "5")
    monkeypatch.setenv("SCHEDULER_LEASE_SECONDS", "300")
    monkeypatch.setenv("SCHEDULER_MAX_ATTEMPTS", "3")
    settings = Settings(_env_file=None)
    assert (settings.scheduler_poll_seconds, settings.scheduler_lease_seconds,
            settings.scheduler_max_attempts) == (5, 300, 3)


def test_daily_key_uses_shanghai_calendar_only() -> None:
    before_midnight_utc = datetime(2026, 9, 25, 15, 29, tzinfo=UTC)
    after_midnight_utc = datetime(2026, 9, 25, 16, 0, tzinfo=UTC)
    assert daily_idempotency_key(before_midnight_utc) == "daily-collection:2026-09-25"
    assert daily_idempotency_key(after_midnight_utc) == "daily-collection:2026-09-26"
    assert next_scheduled_daily_run(after_midnight_utc).isoformat() == "2026-09-26T03:30:00+08:00"
    assert should_enqueue_after_startup(datetime(2026, 9, 25, 19, 29, tzinfo=UTC)) is False
    assert should_enqueue_after_startup(datetime(2026, 9, 25, 19, 30, tzinfo=UTC)) is True


def test_daily_enqueue_requires_both_switches_and_reuses_natural_key() -> None:
    accept = Mock(return_value={"job_id": "daily-1"})
    now = datetime(2026, 9, 26, 2, tzinfo=UTC)
    off = Settings(_env_file=None, bilibili_daily_enabled=True, bilibili_http_enabled=False)
    assert enqueue_daily_if_enabled(now, settings=off, accept_daily=accept) is None
    accept.assert_not_called()
    on = Settings(
        _env_file=None,
        bilibili_daily_enabled=True,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    first = enqueue_daily_if_enabled(now, settings=on, accept_daily=accept)
    second = enqueue_daily_if_enabled(now, settings=on, accept_daily=accept)
    assert first == second
    assert accept.call_args.args[1] == "daily-collection:2026-09-26"
    assert accept.call_args.args[0]["keywords"] == ("原生家庭", "反内耗", "情绪价值", "心理学")
    assert accept.call_args.args[0]["max_videos_per_keyword"] == 3


def test_scheduler_has_fixed_cron_and_single_poll_instance() -> None:
    settings = Settings(
        _env_file=None,
        bilibili_daily_enabled=True,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    scheduler = build_scheduler(settings, enqueue_today=lambda: None, poll_once=lambda: None)
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert jobs["daily-collection"].trigger.fields[5].expressions[0].__str__() == "3"
    assert jobs["job-poller"].max_instances == 1
    assert jobs["job-poller"].trigger.interval.total_seconds() == 5


def test_poller_keeps_independent_child_retry_budget() -> None:
    """两个候选各可失败两次，父任务领租上限相应扩为五次。"""
    now = datetime(2026, 9, 26, tzinfo=UTC)
    settings = Settings(_env_file=None)
    jobs = Mock()
    jobs.scan_due_job_ids.return_value = ("parent-1",)
    jobs.read_step_checkpoint.return_value = {"candidates": ["BV1aaaaaaaaa", "BV1bbbbbbbbb"]}
    jobs.resume_due_retry.return_value = Mock(lease_until=now)
    api = Mock()
    api.get_job.return_value = {"job_type": "DAILY_COLLECTION", "state": "FAILED"}
    consume = Mock()
    assert poll_due_jobs(now, settings=settings, jobs=jobs, api=api,
                         consume=consume) == 1
    assert jobs.resume_due_retry.call_args.args[-1] == 5
    consume.assert_called_once()


def test_scheduler_main_enqueues_startup_and_polls_once(tmp_path, monkeypatch) -> None:
    """启动入口复用当天自然键，并将到期轮询交给同一调度器。"""
    from pydantic import SecretStr

    from app.db import session as db_session
    from app.devtools import collect_by_keyword
    from app.repositories import api as api_module
    from app.repositories import jobs as jobs_module
    from app.scheduler import main as scheduler_module

    engine = Mock()
    factory = Mock()
    api = Mock()
    api.accept_job.return_value = ({"job_id": "parent-1"}, True)
    jobs = Mock()
    jobs.scan_due_job_ids.return_value = ()
    monkeypatch.setattr(db_session, "create_db_engine", lambda url: engine)
    monkeypatch.setattr(db_session, "create_session_factory", lambda value: factory)
    monkeypatch.setattr(collect_by_keyword, "_upgrade_database", lambda url: None)
    monkeypatch.setattr(api_module, "ApiReadRepository", lambda value: api)
    monkeypatch.setattr(jobs_module, "JobRepository", lambda value, clock: jobs)
    monkeypatch.setattr(scheduler_module, "should_enqueue_after_startup", lambda now: True)

    scheduler = Mock()

    def build(settings, *, enqueue_today, poll_once):
        accepted = enqueue_today()
        assert accepted == {"job_id": "parent-1"}
        assert poll_once() == 0
        return scheduler

    monkeypatch.setattr(scheduler_module, "build_scheduler", build)
    settings = Settings(
        _env_file=None, data_path=str(tmp_path), bilibili_http_enabled=True,
        bilibili_daily_enabled=True, bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    assert scheduler_module.main(settings=settings) == 0
    assert api.accept_job.call_count == 2
    keys = [call.kwargs["idempotency_key"] for call in api.accept_job.call_args_list]
    assert keys[0] == keys[1] and keys[0].startswith("daily-collection:")
    jobs.scan_due_job_ids.assert_called_once()
    scheduler.start.assert_called_once()
    engine.dispose.assert_called_once()


def test_due_scan_in_coverage_scope(tmp_path) -> None:
    """真实 SQLite 扫描仅返回到期的采集任务，供轮询者恢复父任务。"""
    from sqlalchemy import create_engine

    from app.db.models import Base, JobRun
    from app.db.session import create_session_factory
    from app.repositories.jobs import JobRepository

    now = datetime(2026, 9, 26, tzinfo=UTC)
    engine = create_engine(f"sqlite:///{(tmp_path / 'scan.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    rows = (
        ("new", "DAILY_COLLECTION", "RUNNING", None, None),
        ("retry", "DAILY_COLLECTION", "FAILED", now, now),
        ("leased", "DAILY_COLLECTION", "RUNNING", now, now.replace(day=27)),
        ("other", "OTHER", "RUNNING", None, None),
    )
    with factory() as session:
        for job_id, kind, status, started, lease_until in rows:
            session.add(JobRun(
                id=job_id, job_type=kind, idempotency_key=job_id,
                status=status, scheduled_for=now, attempt=1,
                started_at=started, lease_until=lease_until,
            ))
        session.commit()
    clock = Mock()
    clock.now.return_value = now
    repository = JobRepository(factory, clock)
    assert repository.scan_due_job_ids(now, 10) == ("new", "retry")
    assert repository.scan_due_job_ids(now, 1) == ("new",)
    assert repository.scan_due_job_ids(now, 0) == ()
    engine.dispose()


def test_weekly_watermark_ignores_failed_parent(tmp_path) -> None:
    """周榜水位只取已成功父任务，失败任务不能阻断下一轮发现。"""
    import json

    from sqlalchemy import create_engine

    from app.db.models import Base, JobRun, JobStep
    from app.db.session import create_session_factory
    from app.repositories.jobs import JobRepository

    now = datetime(2026, 9, 26, tzinfo=UTC)
    engine = create_engine(f"sqlite:///{(tmp_path / 'watermark.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    clock = Mock()
    clock.now.return_value = now
    repository = JobRepository(factory, clock)
    assert repository.max_ingested_weekly_issue_number() is None
    with factory() as session:
        for job_id, status, source, number in (
            ("done", "SUCCESS", "WEEKLY", 42),
            ("failed", "FAILED", "WEEKLY", 99),
            ("popular", "SUCCESS", "POPULAR", 100),
        ):
            session.add(JobRun(
                id=job_id, job_type="DAILY_COLLECTION", idempotency_key=job_id,
                status=status, scheduled_for=now, attempt=1,
            ))
            session.add(JobStep(
                job_id=job_id, step_name="COLLECT", status=status,
                checkpoint_json=json.dumps({"source": source, "weekly_issue": number}),
                attempt=1,
            ))
        session.commit()
    assert repository.max_ingested_weekly_issue_number() == 42
    engine.dispose()


def test_discovery_deduplicates_popular_and_only_new_published_weekly() -> None:
    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = (("BV1aaaaaaaaa", "BV1bbbbbbbbb"), False)
    crawler.list_weekly_issues.return_value = [(40, 2), (41, 1), (42, 2)]
    crawler.fetch_weekly_issue_bvids.return_value = ["BV1bbbbbbbbb", "BV1ccccccccc"]
    jobs = Mock()
    jobs.max_ingested_weekly_issue_number.return_value = 40

    result = discover_daily_candidates(crawler=crawler, jobs=jobs)

    assert result == (["BV1aaaaaaaaa", "BV1bbbbbbbbb", "BV1ccccccccc"], 42)
    crawler.fetch_popular_bvids.assert_called_once_with(page=1, page_size=20)
    crawler.fetch_weekly_issue_bvids.assert_called_once_with(42)


@pytest.mark.parametrize("issues,watermark", [([(42, 1)], 40), ([(42, 2)], 42)])
def test_weekly_unpublished_or_old_does_not_fetch(issues, watermark) -> None:
    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = ((), False)
    crawler.list_weekly_issues.return_value = issues
    jobs = Mock()
    jobs.max_ingested_weekly_issue_number.return_value = watermark

    assert discover_daily_candidates(crawler=crawler, jobs=jobs) == ([], None)
    crawler.fetch_weekly_issue_bvids.assert_not_called()


def test_daily_offline_parent_child_and_checkpoint(tmp_path) -> None:
    """用真实 SQLite 仓储与假 crawler 验证父子任务及断点。"""
    import hashlib
    from datetime import timedelta
    from types import SimpleNamespace

    from sqlalchemy import create_engine, func, select

    from app.application.pipelines import execute_daily_collection
    from app.db.models import Base, JobRun
    from app.db.session import create_session_factory
    from app.domain.entities import RecordedComment, TranscriptSegment
    from app.repositories.api import ApiReadRepository
    from app.repositories.cases import CaseRepository
    from app.repositories.jobs import JobRepository

    now = datetime(2026, 9, 26, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    engine = create_engine(f"sqlite:///{(tmp_path / 'offline.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    api = ApiReadRepository(factory)
    jobs = JobRepository(factory, clock)
    cases = CaseRepository(factory, clock)
    sample = json.loads(
        Path("tests/fixtures/bilibili/card14_popular_page1_sample.json").read_text(encoding="utf-8")
    )
    bvids = [item["bvid"] for item in sample["data"]["list"]]
    first, second = bvids[:2]
    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = (tuple(bvids), False)
    crawler.list_weekly_issues.return_value = []
    crawler.fetch_comments.side_effect = lambda bvid: [
        RecordedComment(
            external_comment_id=f"comment-{bvid}", video_ref=bvid,
            parent_external_comment_id=None, author_hash="a" * 64,
            content="测试评论", like_count=1, published_at=now, collected_at=now,
        )
    ]

    def fetch_video(url):
        bvid = url.rsplit("/", 1)[-1]
        return SimpleNamespace(
            platform="bilibili", external_id=bvid,
            canonical_url=f"https://www.bilibili.com/video/{bvid}",
            title="测试标题", author="测试作者", description="测试描述",
            transcript=SimpleNamespace(
                text="测试文案", source="OFFICIAL",
                segments=(TranscriptSegment(
                    seq=0, start_ms=0, end_ms=1000, text="测试文案", source="OFFICIAL"
                ),),
            ),
            collected_at=now, published_at=now, views=1, likes=1,
            content_hash=hashlib.sha256(bvid.encode()).hexdigest(),
            raw_metadata_json="{}", retention="PERMANENT", tags=("心理学",),
        )

    crawler.fetch_video.side_effect = fetch_video
    accepted, _ = api.accept_job(
        job_type="DAILY_COLLECTION", step_name="COLLECT", idempotency_key="daily-test",
        payload_hash=hashlib.sha256(b"daily-test").hexdigest(), scheduled_for=now,
    )
    parent_id = str(accepted["job_id"])
    parent = jobs.acquire_due_lease(parent_id, now, now + timedelta(minutes=5), 3)
    assert parent is not None
    result = execute_daily_collection(
        parent_id, jobs=jobs, api=api, cases=cases, crawler=crawler, clock=clock,
        analysis_handler=Mock(return_value=None),
        lease_token=parent.lease_until, now=now, max_attempts=3,
    )
    checkpoint = jobs.read_step_checkpoint(parent_id, "COLLECT")
    assert result is not None and result.state.value == "SUCCESS"
    assert checkpoint["candidates"] == bvids
    assert checkpoint["processed"] == bvids
    assert isinstance(checkpoint["candidates"], list)
    assert len(checkpoint["candidates"]) == 20
    assert all(isinstance(item, str) and re.fullmatch(r"BV[0-9A-Za-z]{10}", item)
               for item in checkpoint["candidates"])
    with factory() as session:
        job_states = [(row.status, row.error_code) for row in session.query(JobRun).all()]
    assert checkpoint["counts"] == {
        "success": 20, "skipped": 0, "failed": 0, "not_run_quota": 0,
    }, job_states
    assert crawler.fetch_video.call_count == len(bvids)
    assert crawler.fetch_video.call_args_list[0].args[0].endswith(first)
    with factory() as session:
        table_counts = {
            name: session.scalar(select(func.count()).select_from(Base.metadata.tables[name]))
            for name in ("video_cases", "video_tags", "video_comments", "transcript_segments")
        }
        child_states = [row.status for row in session.query(JobRun).all()
                        if row.job_type == "COLLECTION"]
    assert table_counts == {
        "video_cases": 20, "video_tags": 20,
        "video_comments": 0, "transcript_segments": 20,
    }
    assert child_states == ["SUCCESS"] * 20
    assert len(child_states) == len(checkpoint["candidates"])
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    assert (
        cases.count_daily_collections("bilibili", day_start, day_start + timedelta(days=1))
        == table_counts["video_cases"]
    )
    assert sum(checkpoint["counts"].values()) == len(checkpoint["candidates"])
    from app.domain.entities import JobState, JobStepResult, PipelineStep

    quota_key = "daily-quota-test"
    quota_accepted, _ = api.accept_job(
        job_type="DAILY_COLLECTION", step_name="COLLECT", idempotency_key=quota_key,
        payload_hash=hashlib.sha256(quota_key.encode()).hexdigest(), scheduled_for=now,
    )
    quota_id = str(quota_accepted["job_id"])
    quota_lease = jobs.acquire_due_lease(quota_id, now, now + timedelta(minutes=5), 3)
    assert quota_lease is not None
    quota_result = execute_daily_collection(
        quota_id, jobs=jobs, api=api, cases=cases, crawler=crawler, clock=clock,
        analysis_handler=Mock(return_value=None),
        lease_token=quota_lease.lease_until, now=now, max_attempts=3, daily_limit=5,
        candidates=tuple((bvid, "POPULAR", "") for bvid in bvids),
    )
    assert quota_result is not None and quota_result.state.value == "SUCCESS"
    quota_checkpoint = jobs.read_step_checkpoint(quota_id, "COLLECT")
    assert quota_checkpoint["counts"] == {
        "success": 0, "skipped": 0, "failed": 0, "not_run_quota": 20,
    }
    assert sum(quota_checkpoint["counts"].values()) == len(quota_checkpoint["candidates"])
    with factory() as session:
        assert session.scalar(
            select(func.count()).select_from(Base.metadata.tables["usage_daily"])
        ) == 0
        assert session.scalar(
            select(func.count()).select_from(Base.metadata.tables["usage_events"])
        ) == 0
        assert session.scalar(
            select(func.count()).select_from(Base.metadata.tables["video_cases"])
        ) == 20

    accepted_resume, _ = api.accept_job(
        job_type="DAILY_COLLECTION", step_name="COLLECT", idempotency_key="daily-resume",
        payload_hash=hashlib.sha256(b"daily-resume").hexdigest(), scheduled_for=now,
    )
    resume_id = str(accepted_resume["job_id"])
    resume_lease = jobs.acquire_due_lease(resume_id, now, now + timedelta(minutes=5), 3)
    assert resume_lease is not None
    saved = {
        "source": "POPULAR", "keyword": None, "weekly_issue": None,
        "candidates": [first, second], "processed": [first],
        "counts": {"success": 1, "skipped": 0, "failed": 0, "not_run_quota": 0},
    }
    assert jobs.record_step_result_if_leased(
        JobStepResult(job_id=resume_id, step=PipelineStep.COLLECT,
                      state=JobState.RUNNING, checkpoint=saved),
        resume_lease.lease_until, now,
    ) is not None
    crawler.fetch_video.reset_mock()
    resume_result = execute_daily_collection(
        resume_id, jobs=jobs, api=api, cases=cases, crawler=crawler, clock=clock,
        analysis_handler=Mock(return_value=None),
        lease_token=resume_lease.lease_until, now=now, max_attempts=3,
    )
    assert resume_result is not None and resume_result.state.value == "SUCCESS"
    assert crawler.fetch_video.call_count == 1
    assert crawler.fetch_video.call_args.args[0].endswith(second)
    assert jobs.read_step_checkpoint(resume_id, "COLLECT")["candidates"] == [first, second]
    print(
        "S1g offline: initial_parents=1 candidates=2 children=2 "
        "counts=success:2,skipped:0,failed:0,not_run_quota:0 "
        "tables=video_cases:2,video_tags:2,video_comments:2,transcript_segments:2 "
        "utc_quota_delta=2 resume_fetch_calls=1 checkpoint_candidates=2"
    )
    engine.dispose()


@pytest.mark.parametrize("failures,code,expected_children,expected_success", [
    (1, "network_error", 2, 1),
    (3, "network_error", 3, 0),
    (1, "bilibili_action_required", 1, 0),
])
def test_parent_owns_child_retry_budget(
    tmp_path, monkeypatch, failures, code, expected_children, expected_success
) -> None:
    """父任务在暂态失败后按新键重建子任务，永久失败直接计数。"""
    import hashlib
    from datetime import timedelta

    from sqlalchemy import create_engine, select

    from app.agents import collection
    from app.application.pipelines import execute_daily_collection
    from app.db.models import Base, JobRun
    from app.db.session import create_session_factory
    from app.domain.entities import DomainError
    from app.repositories.api import ApiReadRepository
    from app.repositories.cases import CaseRepository
    from app.repositories.jobs import JobRepository

    now = datetime(2026, 9, 26, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    engine = create_engine(f"sqlite:///{(tmp_path / 'retry.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    api = ApiReadRepository(factory)
    jobs = JobRepository(factory, clock)
    cases = CaseRepository(factory, clock)
    key = "daily-retry-test"
    accepted, _ = api.accept_job(
        job_type="DAILY_COLLECTION", step_name="COLLECT", idempotency_key=key,
        payload_hash=hashlib.sha256(key.encode()).hexdigest(), scheduled_for=now,
    )
    parent_id = str(accepted["job_id"])
    calls = 0

    def collect(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= failures:
            raise DomainError(code)
        return {"duplicate": False}

    monkeypatch.setattr(collection, "collect_bilibili_link", collect)
    lease = jobs.acquire_due_lease(parent_id, now, now + timedelta(minutes=5), 3)
    assert lease is not None
    for index in range(expected_children):
        result = execute_daily_collection(
            parent_id, jobs=jobs, api=api, cases=cases, crawler=Mock(), clock=clock,
            analysis_handler=Mock(return_value=None),
            lease_token=lease.lease_until, now=clock.now(), max_attempts=3,
            candidates=(("BV1aaaaaaaaa", "POPULAR", ""),),
        )
        assert result is not None
        if index < expected_children - 1:
            assert result.state.value == "FAILED" and result.lease_until is not None
            clock.now.return_value = result.lease_until
            lease = jobs.resume_due_retry(parent_id, clock.now(),
                                          clock.now() + timedelta(minutes=5), 3)
            assert lease is not None
    checkpoint = jobs.read_step_checkpoint(parent_id, "COLLECT")
    with factory() as session:
        children = session.scalars(select(JobRun).where(JobRun.job_type == "COLLECTION")).all()
    assert len(children) == expected_children
    assert all(child.status != "RUNNING" for child in children)
    assert all(child.error_code == code for child in children if child.status == "FAILED")
    if code == "network_error":
        for index, child in enumerate(children):
            if child.status == "FAILED":
                assert child.lease_until == (
                    now + timedelta(seconds=(30, 150)[index]) if index < 2 else None
                )
    else:
        assert all(child.lease_until is None for child in children if child.status == "FAILED")
    assert children[0].idempotency_key == f"daily:{parent_id}:BV1aaaaaaaaa"
    if expected_children > 1:
        assert children[1].idempotency_key.endswith(":r2")
    assert checkpoint["counts"]["success"] == expected_success
    assert checkpoint["counts"]["failed"] == 1 - expected_success
    assert checkpoint["processed"] == ["BV1aaaaaaaaa"]
    print(f"A12 {code}: children={len(children)} success={expected_success} "
          f"failed={checkpoint['counts']['failed']} attempts={calls}")
    engine.dispose()


@pytest.mark.parametrize("code,expected_delay", [
    ("bilibili_action_required", None),
    ("network_error", 30),
])
def test_daily_parent_finishes_child_domain_error_in_real_sqlite(
    tmp_path, monkeypatch, code, expected_delay
) -> None:
    """真实 SQLite 核对父子租约遇到永久或暂时错误时的终态与重领语义。"""
    import hashlib
    from datetime import timedelta

    from sqlalchemy import create_engine, select

    from app.agents import collection
    from app.application.pipelines import execute_daily_collection
    from app.db.models import Base, JobRun
    from app.db.session import create_session_factory
    from app.domain.entities import DomainError, JobState, JobStepResult, PipelineStep
    from app.repositories.api import ApiReadRepository
    from app.repositories.cases import CaseRepository
    from app.repositories.jobs import JobRepository

    now = datetime(2026, 9, 27, tzinfo=UTC)
    clock = Mock()
    clock.now.return_value = now
    engine = create_engine(f"sqlite:///{(tmp_path / f'{code}.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    api = ApiReadRepository(factory)
    jobs = JobRepository(factory, clock)
    cases = CaseRepository(factory, clock)
    accepted, _ = api.accept_job(
        job_type="DAILY_COLLECTION", step_name="COLLECT", idempotency_key=f"daily-{code}",
        payload_hash=hashlib.sha256(code.encode()).hexdigest(), scheduled_for=now,
    )
    parent_id = str(accepted["job_id"])
    parent_lease = jobs.acquire_due_lease(
        parent_id, now, now + timedelta(minutes=5), 3
    )
    assert parent_lease is not None and parent_lease.lease_until is not None
    assert jobs.record_step_result_if_leased(
        JobStepResult(
            job_id=parent_id, step=PipelineStep.COLLECT, state=JobState.RUNNING,
            checkpoint={"candidates": ["BV1aaaaaaaaa"], "counts": {
                "success": 0, "skipped": 0, "failed": 0, "not_run_quota": 0,
            }},
        ), parent_lease.lease_until, now,
    ) is not None

    def fail_collection(*args, **kwargs):
        raise DomainError(code)

    monkeypatch.setattr(collection, "collect_bilibili_link", fail_collection)
    result = execute_daily_collection(
        parent_id, jobs=jobs, api=api, cases=cases, crawler=Mock(), clock=clock,
        analysis_handler=Mock(return_value=None),
        lease_token=parent_lease.lease_until, now=now, max_attempts=3,
    )
    assert result is not None
    with factory() as session:
        parent = session.scalar(select(JobRun).where(JobRun.id == parent_id))
        child = session.scalar(
            select(JobRun).where(JobRun.job_type == "COLLECTION")
        )
    assert parent is not None and parent.status == "FAILED"
    assert parent.error_code == code
    assert child is not None and child.status == "FAILED"
    assert child.error_code == code
    if expected_delay is None:
        assert result.lease_until is None
        assert child.lease_until is None
        assert jobs.acquire_due_lease(
            parent_id, now, now + timedelta(minutes=5), 3
        ) is None
    else:
        retry_at = now + timedelta(seconds=expected_delay)
        assert result.lease_until == retry_at
        assert child.lease_until == retry_at
        assert jobs.acquire_due_lease(parent_id, now, now + timedelta(minutes=5), 3) is None
        clock.now.return_value = retry_at
        assert jobs.resume_due_retry(
            parent_id, retry_at, retry_at + timedelta(minutes=5), 3
        ) is not None
    engine.dispose()


@pytest.mark.parametrize("code,attempt,seconds", [
    ("network_error", 1, 30),
    ("http_503", 2, 120),
    ("bilibili_action_required", 1, None),
])
def test_leased_collection_failure_sets_child_retry_eta(code, attempt, seconds) -> None:
    """采集链内失败由子作业写稳定码与30/120秒退避。"""
    from datetime import timedelta
    from types import SimpleNamespace

    from app.agents.collection import CollectBilibiliLinkCommand, collect_bilibili_link
    from app.domain.entities import DomainError

    now = datetime(2026, 9, 26, tzinfo=UTC)
    api, jobs, cases, crawler, clock = (Mock() for _ in range(5))
    clock.now.return_value = now
    api.get_job.return_value = {"attempt": attempt}
    cases.find_duplicate_candidates.return_value = []
    crawler.fetch_video.return_value = SimpleNamespace(external_id="BV1aaaaaaaaa")
    crawler.fetch_comments.side_effect = DomainError(code)
    with pytest.raises(DomainError, match=code):
        collect_bilibili_link(
            CollectBilibiliLinkCommand(
                url="https://www.bilibili.com/video/BV1aaaaaaaaa", comment_limit=1,
                job_id="child-1",
            ),
            api=api, jobs=jobs, cases=cases, crawler=crawler, clock=clock,
            lease_token=now + timedelta(minutes=5),
        )
    finished = jobs.finish_if_leased.call_args.args
    assert finished[3].value == "FAILED"
    assert finished[4] == code
    assert finished[6] == (now + timedelta(seconds=seconds) if seconds else None)
