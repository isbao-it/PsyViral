from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from app.agents.collection import CollectBilibiliLinkCommand, collect_bilibili_link
from app.domain.entities import (
    CollectionPersistResult,
    DomainError,
    RecordedComment,
    RecordedVideo,
    TranscriptPayload,
    VideoCase,
)


def _video(source: str = "NONE") -> RecordedVideo:
    transcript = TranscriptPayload(
        video_ref="BV1xx411c7mD",
        text=None,
        source=source,
        segments=(),
        is_complete=False,
        quality_code="NO_SUBTITLE",
    )
    return RecordedVideo(
        platform="bilibili",
        external_id="BV1xx411c7mD",
        canonical_url="https://www.bilibili.com/video/BV1xx411c7mD",
        title="private title",
        author=None,
        description=None,
        tags=(),
        transcript=transcript,
        published_at=None,
        collected_at=datetime.now(UTC),
        views=1,
        likes=1,
        content_hash="a" * 64,
        raw_metadata_json="{}",
        retention="PERMANENT",
    )


def _dependencies(video=None, comments=()):
    api = Mock()
    api.accept_job.return_value = ({"job_id": "job-1", "state": "RUNNING"}, False)
    jobs = Mock()
    cases = Mock()
    cases.find_duplicate_candidates.return_value = ()
    cases.store_collection.return_value = CollectionPersistResult(case_id="case-1", duplicate=False)
    crawler = Mock()
    crawler.fetch_video.return_value = video or _video()
    crawler.fetch_comments.return_value = comments
    clock = Mock()
    clock.now.return_value = datetime.now(UTC)
    return api, jobs, cases, crawler, clock


def test_collection_success_records_both_steps_and_returns_only_frozen_fields():
    api, jobs, cases, crawler, clock = _dependencies(
        comments=(
            RecordedComment(
                external_comment_id="comment-1",
                video_ref="BV1xx411c7mD",
                parent_external_comment_id=None,
                author_hash="a" * 64,
                content="comment",
                like_count=0,
                published_at=None,
                collected_at=datetime.now(UTC),
            ),
            RecordedComment(
                external_comment_id="comment-2",
                video_ref="BV1xx411c7mD",
                parent_external_comment_id=None,
                author_hash="b" * 64,
                content="comment",
                like_count=0,
                published_at=None,
                collected_at=datetime.now(UTC),
            ),
        )
    )
    result = collect_bilibili_link(
        CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )
    assert set(result) == {
        "job_id",
        "case_id",
        "duplicate",
        "status",
        "transcript_source",
        "comment_count",
    }
    assert result == {
        "job_id": "job-1",
        "case_id": "case-1",
        "duplicate": False,
        "status": "SUCCESS",
        "transcript_source": "NONE",
        "comment_count": 2,
    }
    assert [call.args[0].step.value for call in jobs.record_step_result.call_args_list] == [
        "COLLECT",
        "TRANSCRIPT",
    ]
    assert all(
        call.args[0].state.value == "SUCCESS" for call in jobs.record_step_result.call_args_list
    )
    assert jobs.finish.call_args.args[1].value == "SUCCESS"


def test_leased_collection_records_collect_without_finishing_pipeline_job() -> None:
    """调度租约下仅记录采集结果，由线性步进器继续推进字幕和分析。"""
    from datetime import timedelta

    from app.domain.entities import PipelineStep

    api, jobs, cases, crawler, clock = _dependencies()
    lease_token = clock.now.return_value + timedelta(minutes=5)
    jobs.record_step_result_if_leased.return_value = object()

    result = collect_bilibili_link(
        CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id="job-1"),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
        lease_token=lease_token,
    )

    recorded = jobs.record_step_result_if_leased.call_args.args[0]
    assert recorded.step is PipelineStep.COLLECT
    assert recorded.checkpoint == {"case_id": "case-1"}
    jobs.finish_if_leased.assert_not_called()
    jobs.record_step_result.assert_not_called()
    assert result["status"] == "RUNNING"


@pytest.mark.parametrize("failure_step", ["COLLECT", "TRANSCRIPT"])
def test_collection_failures_are_classified_and_job_is_closed(failure_step):
    api, jobs, cases, crawler, clock = _dependencies()
    if failure_step == "COLLECT":
        crawler.fetch_video.side_effect = DomainError("invalid_external_content")
    else:
        crawler.fetch_video.side_effect = DomainError("invalid_subtitle_payload")
    with pytest.raises(DomainError):
        collect_bilibili_link(
            CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=10, job_id=None),
            api=api,
            jobs=jobs,
            cases=cases,
            crawler=crawler,
            clock=clock,
        )
    assert jobs.finish.call_args.args[1].value == "FAILED"
    assert jobs.finish.call_args.args[2] in {"invalid_external_content", "invalid_subtitle_payload"}
    assert jobs.finish.call_args.args[3] == "采集任务失败"
    assert jobs.record_step_result.call_args.args[0].step.value == failure_step


def test_unexpected_crawler_error_is_internal_and_fails_collect_step():
    """意外异常使用内部错误码并将失败记在COLLECT步骤。"""
    api, jobs, cases, crawler, clock = _dependencies()
    crawler.fetch_video.side_effect = RuntimeError("unexpected failure")

    with pytest.raises(DomainError) as raised:
        collect_bilibili_link(
            CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=10, job_id=None),
            api=api,
            jobs=jobs,
            cases=cases,
            crawler=crawler,
            clock=clock,
        )

    assert raised.value.code == "internal_error"
    assert jobs.finish.call_args.args[1].value == "FAILED"
    assert jobs.finish.call_args.args[2] == "internal_error"
    assert jobs.record_step_result.call_args.args[0].step.value == "COLLECT"
    assert jobs.record_step_result.call_args.args[0].state.value == "FAILED"


def test_unexpected_crawler_error_persists_failed_job_status(tmp_path):
    """意外采集异常通过真实临时SQLite仓储收口为FAILED。"""
    from unittest.mock import Mock

    from sqlalchemy import text

    from app.db.base import Base
    from app.db.session import create_db_engine, create_session_factory
    from app.repositories.api import ApiReadRepository
    from app.repositories.cases import CaseRepository
    from app.repositories.jobs import JobRepository

    engine = create_db_engine(f"sqlite:///{(tmp_path / 'failed-job.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    clock = Mock()
    clock.now.return_value = datetime(2026, 9, 25, tzinfo=UTC)
    api = ApiReadRepository(factory)
    jobs = JobRepository(factory, clock)
    cases = CaseRepository(factory, clock)
    crawler = Mock()
    crawler.fetch_video.side_effect = RuntimeError("unexpected failure")

    try:
        with pytest.raises(DomainError) as raised:
            collect_bilibili_link(
                CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None),
                api=api,
                jobs=jobs,
                cases=cases,
                crawler=crawler,
                clock=clock,
            )

        with engine.connect() as connection:
            status = connection.execute(text("SELECT status FROM job_runs")).scalar_one()
        assert raised.value.code == "internal_error"
        assert status == "FAILED"
    finally:
        engine.dispose()


def test_asr_unavailable_domain_error_remains_transcript_failure():
    """ASR领域错误保持原码，并把失败归到TRANSCRIPT步骤。"""
    api, jobs, cases, crawler, clock = _dependencies()
    crawler.fetch_video.side_effect = DomainError("asr_unavailable")

    with pytest.raises(DomainError) as raised:
        collect_bilibili_link(
            CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=10, job_id=None),
            api=api,
            jobs=jobs,
            cases=cases,
            crawler=crawler,
            clock=clock,
        )

    assert raised.value.code == "asr_unavailable"
    assert jobs.finish.call_args.args[1].value == "FAILED"
    assert jobs.finish.call_args.args[2] == "asr_unavailable"
    assert jobs.record_step_result.call_args.args[0].step.value == "TRANSCRIPT"
    assert jobs.record_step_result.call_args.args[0].state.value == "FAILED"


def test_bg07_collection_never_analyzes_calls_llm_or_scheduler(monkeypatch):
    """同步采集只写COLLECT与TRANSCRIPT，不调用分析、LLM或scheduler。"""
    import sys

    from app.domain.entities import PipelineStep

    api, jobs, cases, crawler, clock = _dependencies()
    llm = Mock()
    scheduler = Mock()
    monkeypatch.setitem(sys.modules, "app.scheduler", scheduler)
    result = collect_bilibili_link(
        CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )
    steps = [call.args[0].step for call in jobs.record_step_result.call_args_list]
    assert PipelineStep.ANALYZE not in steps
    assert [step.value for step in steps] == ["COLLECT", "TRANSCRIPT"]
    llm.generate.assert_not_called()
    llm.generate_metered.assert_not_called()
    scheduler.assert_not_called()
    assert result["status"] == "SUCCESS"


def test_url_fetches_video_once_before_accepting_and_uses_returned_external_id():
    api, jobs, cases, crawler, clock = _dependencies()
    url = "https://www.bilibili.com/video/BV1xx411c7mD"

    collect_bilibili_link(
        CollectBilibiliLinkCommand(url=url, comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )

    crawler.fetch_video.assert_called_once_with(url)
    assert api.accept_job.call_args.kwargs["idempotency_key"].endswith("BV1xx411c7mD")
    assert cases.store_collection.call_args.args[0].external_id == "BV1xx411c7mD"
    crawler.fetch_comments.assert_called_once_with("BV1xx411c7mD")


def test_bare_id_keeps_shortcut_before_fetching_video():
    api, jobs, cases, crawler, clock = _dependencies()
    collect_bilibili_link(
        CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )

    api.accept_job.assert_called_once()
    crawler.fetch_video.assert_called_once_with("BV1xx411c7mD")
    assert api.accept_job.call_args.kwargs["idempotency_key"].endswith("BV1xx411c7mD")


def test_real_sqlite_duplicate_uses_video_case_projection_without_writes(tmp_path):
    """真实仓储返回 VideoCase 时，重复采集不再取评论或写入证据。"""
    from unittest.mock import Mock

    from sqlalchemy import func, select

    from app.db.base import Base
    from app.db.models import TranscriptSegment, VideoCase, VideoComment, VideoTag
    from app.db.session import create_db_engine, create_session_factory
    from app.repositories.api import ApiReadRepository
    from app.repositories.cases import CaseRepository
    from app.repositories.jobs import JobRepository

    engine = create_db_engine(f"sqlite:///{(tmp_path / 'cases.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    clock = Mock()
    clock.now.return_value = datetime(2026, 9, 25, tzinfo=UTC)
    api = ApiReadRepository(factory)
    jobs = JobRepository(factory, clock)
    cases = CaseRepository(factory, clock)
    crawler = Mock()
    crawler.fetch_video.return_value = _video()
    crawler.fetch_comments.return_value = ()
    command = CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None)

    try:
        first = collect_bilibili_link(
            command, api=api, jobs=jobs, cases=cases, crawler=crawler, clock=clock
        )
        assert first["duplicate"] is False
        with engine.connect() as connection:
            before = tuple(
                connection.scalar(select(func.count()).select_from(model))
                for model in (VideoCase, VideoTag, VideoComment, TranscriptSegment)
            )
        stored = Mock(wraps=cases.store_collection)
        cases.store_collection = stored
        crawler.fetch_video.reset_mock()
        crawler.fetch_comments.reset_mock()

        result = collect_bilibili_link(
            command, api=api, jobs=jobs, cases=cases, crawler=crawler, clock=clock
        )

        with engine.connect() as connection:
            after = tuple(
                connection.scalar(select(func.count()).select_from(model))
                for model in (VideoCase, VideoTag, VideoComment, TranscriptSegment)
            )
        assert result == {
            "job_id": None,
            "case_id": first["case_id"],
            "duplicate": True,
            "status": "SUCCESS",
            "transcript_source": None,
            "comment_count": None,
        }
        assert after == before
        crawler.fetch_video.assert_not_called()
        crawler.fetch_comments.assert_not_called()
        stored.assert_not_called()
    finally:
        engine.dispose()


def test_duplicate_natural_key_returns_existing_case_without_side_effects():
    api, jobs, cases, crawler, clock = _dependencies()
    cases.find_duplicate_candidates.return_value = [
        VideoCase(id="existing-case", title="existing title")
    ]

    result = collect_bilibili_link(
        CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )

    assert result == {
        "job_id": None,
        "case_id": "existing-case",
        "duplicate": True,
        "status": "SUCCESS",
        "transcript_source": None,
        "comment_count": None,
    }
    cases.find_duplicate_candidates.assert_called_once()
    query = cases.find_duplicate_candidates.call_args.args[0]
    assert (query.platform, query.external_id, query.canonical_url, query.content_hash) == (
        "bilibili",
        "BV1xx411c7mD",
        "https://www.bilibili.com/video/BV1xx411c7mD",
        None,
    )
    crawler.fetch_video.assert_not_called()
    crawler.fetch_comments.assert_not_called()
    cases.store_collection.assert_not_called()
    api.accept_job.assert_not_called()
    jobs.acquire_lease.assert_not_called()
    jobs.record_step_result.assert_not_called()
    jobs.finish.assert_not_called()


def test_duplicate_url_fetches_video_only_to_resolve_external_id():
    api, jobs, cases, crawler, clock = _dependencies()
    cases.find_duplicate_candidates.return_value = [
        VideoCase(id="existing-case", title="existing title")
    ]
    url = "https://www.bilibili.com/video/BV1xx411c7mD"

    result = collect_bilibili_link(
        CollectBilibiliLinkCommand(url=url, comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )

    assert result["duplicate"] is True
    crawler.fetch_video.assert_called_once_with(url)
    crawler.fetch_comments.assert_not_called()
    cases.store_collection.assert_not_called()
    api.accept_job.assert_not_called()
    jobs.acquire_lease.assert_not_called()
    jobs.finish.assert_not_called()


def test_duplicate_bare_id_returns_without_any_network_call():
    api, jobs, cases, crawler, clock = _dependencies()
    cases.find_duplicate_candidates.return_value = [
        VideoCase(id="existing-case", title="existing title")
    ]

    result = collect_bilibili_link(
        CollectBilibiliLinkCommand(url="BV1xx411c7mD", comment_limit=5, job_id=None),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )

    assert result["duplicate"] is True
    assert result["case_id"] == "existing-case"
    crawler.fetch_video.assert_not_called()
    crawler.fetch_comments.assert_not_called()
    cases.store_collection.assert_not_called()
    api.accept_job.assert_not_called()
    jobs.acquire_lease.assert_not_called()
    jobs.finish.assert_not_called()


def test_first_url_collection_keeps_fetch_accept_lease_comment_store_step_finish_order():
    api, jobs, cases, crawler, clock = _dependencies()
    events = Mock()
    events.attach_mock(crawler.fetch_video, "fetch_video")
    events.attach_mock(api.accept_job, "accept_job")
    events.attach_mock(jobs.acquire_lease, "acquire_lease")
    events.attach_mock(crawler.fetch_comments, "fetch_comments")
    events.attach_mock(cases.store_collection, "store_collection")
    events.attach_mock(jobs.record_step_result, "record_step_result")
    events.attach_mock(jobs.finish, "finish")

    collect_bilibili_link(
        CollectBilibiliLinkCommand(
            url="https://www.bilibili.com/video/BV1xx411c7mD", comment_limit=5, job_id=None
        ),
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
    )

    assert [call[0] for call in events.mock_calls] == [
        "fetch_video",
        "accept_job",
        "acquire_lease",
        "fetch_comments",
        "store_collection",
        "record_step_result",
        "record_step_result",
        "finish",
    ]
