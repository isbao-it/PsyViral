"""M-01案例仓储的真实SQLite集成测试。"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import (
    CaseCreateCommand,
    CaseDuplicateQuery,
    CaseListQuery,
    CaseRevisionPatch,
    DomainError,
    RecordedComment,
    TranscriptSegment,
    VideoCase,
)
from app.repositories import CaseRepository
from tests.integration.repositories.conftest import FixedClock, RepositoryRows


def _command(case_id: str, **overrides: Any) -> CaseCreateCommand:
    """构造字段完整且唯一的案例创建命令。"""
    values: dict[str, Any] = {
        "id": case_id,
        "platform": "bilibili",
        "external_id": f"external-{case_id}",
        "canonical_url": f"https://example.invalid/{case_id}",
        "title": f"标题-{case_id}",
        "collected_at": datetime(2026, 9, 10, tzinfo=UTC),
        "description": f"描述-{case_id}",
        "content_hash": f"hash-{case_id}",
    }
    values.update(overrides)
    return CaseCreateCommand(**values)


def _seed_first_revision(rows: RepositoryRows, case_id: str, actor: str = "u1") -> None:
    """为乐观锁案例建立真实的revision=1审计基线。"""
    rows.insert(
        "case_revisions",
        id=f"revision-{case_id}-1",
        case_id=case_id,
        revision_no=1,
        before_json="{}",
        after_json="{}",
        reason="首次采集",
        actor_user_id=actor,
    )


def test_case_add_list_and_duplicate_candidates_return_domain_cases(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """创建状态、可见筛选、稳定排序和三种去重材料必须精确生效。"""
    repository = CaseRepository(repository_factory, fixed_clock)
    created = repository.add(
        _command(
            "v1",
            platform="xigua",
            author="作者",
            transcript="逐字稿",
            transcript_source="subtitle",
            published_at=datetime(2026, 9, 9, tzinfo=UTC),
            views=10,
            likes=2,
            raw_metadata_json='{"source":"test"}',
            retention="PERMANENT",
        )
    )
    repository_rows.insert(
        "video_cases",
        id="v2",
        platform="bilibili",
        external_id="external-v2",
        canonical_url="https://example.invalid/v2",
        title="已删",
        collected_at=datetime(2026, 9, 10, tzinfo=UTC),
        visible=0,
        deleted_at=datetime(2026, 9, 11, tzinfo=UTC),
        revision=1,
        analysis_stale=0,
    )
    repository_rows.insert(
        "video_cases",
        id="v3",
        platform="bilibili",
        external_id="external-v3",
        canonical_url="https://example.invalid/v3",
        title="不可见",
        collected_at=datetime(2026, 9, 10, tzinfo=UTC),
        visible=0,
        revision=1,
        analysis_stale=0,
    )

    assert isinstance(created, VideoCase)
    assert created.visible is True
    assert created.deleted_at is None
    assert created.hidden_reason is None
    assert created.revision == 1
    assert [case.id for case in repository.list_visible(CaseListQuery())] == ["v1"]
    assert repository_rows.rows(
        "SELECT platform, external_id, canonical_url, title, author, description, transcript, "
        "transcript_source, published_at, collected_at, views, likes, content_hash, "
        "raw_metadata_json, retention, visible, deleted_at, hidden_reason, revision, "
        "current_analysis_id, analysis_stale, duplicate_of_id FROM video_cases WHERE id='v1'"
    ) == [
        (
            "xigua",
            "external-v1",
            "https://example.invalid/v1",
            "标题-v1",
            "作者",
            "描述-v1",
            "逐字稿",
            "subtitle",
            datetime(2026, 9, 9, tzinfo=UTC).isoformat(),
            datetime(2026, 9, 10, tzinfo=UTC).isoformat(),
            10,
            2,
            "hash-v1",
            '{"source":"test"}',
            "PERMANENT",
            1,
            None,
            None,
            1,
            None,
            0,
            None,
        )
    ]

    repository.add(
        _command(
            "q1",
            title="沟通方法",
            collected_at=datetime(2026, 9, 12, tzinfo=UTC),
            views=100,
        )
    )
    repository.add(
        _command(
            "q2",
            title="其他",
            description="沟通案例",
            collected_at=datetime(2026, 9, 11, tzinfo=UTC),
            views=None,
        )
    )
    repository.add(
        _command(
            "q3",
            platform="douyin",
            title="其他",
            collected_at=datetime(2026, 9, 11, tzinfo=UTC),
            views=300,
        )
    )
    assert [case.id for case in repository.list_visible(CaseListQuery(platform="bilibili"))] == [
        "q1",
        "q2",
    ]
    assert [
        case.id
        for case in repository.list_visible(
            CaseListQuery(
                collected_from=datetime(2026, 9, 11, tzinfo=UTC),
                collected_before=datetime(2026, 9, 12, tzinfo=UTC),
            )
        )
    ] == ["q2", "q3"]
    assert [case.id for case in repository.list_visible(CaseListQuery(search_text="沟通"))] == [
        "q1",
        "q2",
    ]
    assert [
        case.id
        for case in repository.list_visible(
            CaseListQuery(
                collected_from=datetime(2026, 9, 11, tzinfo=UTC),
                collected_before=datetime(2026, 9, 13, tzinfo=UTC),
            )
        )
    ] == ["q1", "q2", "q3"]
    assert [
        case.id
        for case in repository.list_visible(
            CaseListQuery(
                collected_from=datetime(2026, 9, 11, tzinfo=UTC),
                collected_before=datetime(2026, 9, 13, tzinfo=UTC),
                sort="views_desc",
            )
        )
    ] == ["q3", "q1", "q2"]
    assert [
        case.id
        for case in repository.list_visible(
            CaseListQuery(
                collected_from=datetime(2026, 9, 11, tzinfo=UTC),
                collected_before=datetime(2026, 9, 13, tzinfo=UTC),
                limit=1,
                offset=1,
            )
        )
    ] == ["q2"]
    repository.add(
        _command(
            "q4",
            title="100%真实命中",
            collected_at=datetime(2026, 9, 9, tzinfo=UTC),
        )
    )
    assert [case.id for case in repository.list_visible(CaseListQuery(search_text="%"))] == ["q4"]

    repository.add(_command("d1", external_id="shared-external"))
    repository.add(_command("d2", canonical_url="https://example.invalid/shared"))
    repository.add(_command("d3", content_hash="shared-hash"))
    candidates = repository.find_duplicate_candidates(
        CaseDuplicateQuery(
            platform="bilibili",
            external_id="shared-external",
            canonical_url="https://example.invalid/shared",
            content_hash="shared-hash",
        )
    )
    assert [case.id for case in candidates] == ["d1", "d2", "d3"]
    assert all(isinstance(case, VideoCase) for case in candidates)

    before = repository_rows.count("video_cases")
    with pytest.raises(DomainError) as exc_info:
        repository.add(_command("conflict", platform="xigua", external_id="external-v1"))
    assert exc_info.value.code == "duplicate_case"
    assert repository_rows.count("video_cases") == before


def test_case_revision_compare_and_swap_writes_one_audit(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """修订成功只加一版审计，过期revision必须主行与审计均不变。"""
    repository_rows.user("u1")
    repository = CaseRepository(repository_factory, fixed_clock)
    repository.add(_command("v1", title="旧标题"))

    changed = repository.revise(
        "v1",
        1,
        CaseRevisionPatch(title="新标题", reason="纠正标题", actor_user_id="u1"),
    )

    assert changed.title == "新标题"
    assert changed.revision == 2
    assert repository_rows.scalar("SELECT analysis_stale FROM video_cases WHERE id='v1'") == 1
    assert repository_rows.rows(
        "SELECT revision_no, reason, actor_user_id FROM case_revisions "
        "WHERE case_id='v1' ORDER BY revision_no"
    ) == [(1, "首次入库", "system-case-ingestion-v1"), (2, "纠正标题", "u1")]

    before_case = repository_rows.rows(
        "SELECT title, revision, analysis_stale FROM video_cases WHERE id='v1'"
    )
    before_audit = repository_rows.rows(
        "SELECT revision_no, reason, actor_user_id FROM case_revisions "
        "WHERE case_id='v1' ORDER BY revision_no"
    )
    with pytest.raises(DomainError) as exc_info:
        repository.revise(
            "v1",
            1,
            CaseRevisionPatch(title="覆盖", reason="过期写", actor_user_id="u1"),
        )
    assert exc_info.value.code == "revision_conflict"
    assert (
        repository_rows.rows(
            "SELECT title, revision, analysis_stale FROM video_cases WHERE id='v1'"
        )
        == before_case
    )
    assert (
        repository_rows.rows(
            "SELECT revision_no, reason, actor_user_id FROM case_revisions "
            "WHERE case_id='v1' ORDER BY revision_no"
        )
        == before_audit
    )


def test_case_soft_delete_restore_and_restrict_truth_table(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """软删恢复只改主状态，真实证据与RESTRICT外键必须原样保留。"""
    repository_rows.user("u1")
    repository_rows.insert(
        "job_runs",
        id="j1",
        job_type="COLLECT",
        idempotency_key="job-v1",
        status="RUNNING",
        scheduled_for=datetime(2026, 9, 10, tzinfo=UTC),
        attempt=1,
    )
    repository = CaseRepository(repository_factory, fixed_clock)
    repository.add(_command("v1"))
    repository_rows.insert(
        "case_analyses",
        id="a1",
        case_id="v1",
        summary="摘要",
        psychology_json="{}",
        evidence_json="{}",
        model_provider="fake",
        model_name="fake",
        prompt_version="v1",
        input_hash="hash-a1",
        version_no=1,
        source_case_revision=1,
        status="SUCCESS",
        job_id="j1",
    )
    repository_rows.insert(
        "video_comments",
        id="c1",
        case_id="v1",
        external_comment_id="comment-1",
        content="证据",
        like_count=1,
        collected_at=datetime(2026, 9, 10, tzinfo=UTC),
    )

    deleted = repository.soft_delete("v1", 1, "重复案例", "u1")
    assert deleted.visible is False
    assert deleted.deleted_at == fixed_clock.now()
    assert repository.list_visible(CaseListQuery(search_text="标题-v1")) == []
    assert [
        repository_rows.count(table)
        for table in ("video_cases", "case_revisions", "case_analyses", "video_comments")
    ] == [1, 2, 1, 1]
    assert repository_rows.rows(
        "SELECT revision_no, reason, actor_user_id FROM case_revisions "
        "WHERE case_id='v1' ORDER BY revision_no"
    )[-1] == (2, "重复案例", "u1")

    with pytest.raises(IntegrityError):
        with repository_db.begin() as connection:
            connection.execute(text("DELETE FROM video_cases WHERE id='v1'"))
    with pytest.raises(IntegrityError):
        repository_rows.insert(
            "video_comments",
            id="bad-comment",
            case_id="missing",
            external_comment_id="bad",
            content="非法",
            like_count=0,
            collected_at=datetime(2026, 9, 10, tzinfo=UTC),
        )
    assert [
        repository_rows.count(table)
        for table in ("video_cases", "case_revisions", "case_analyses", "video_comments")
    ] == [1, 2, 1, 1]

    restored = repository.restore("v1", 2, "确认保留", "u1")
    assert restored.visible is True
    assert restored.deleted_at is None
    assert restored.hidden_reason is None
    assert restored.revision == 3
    assert repository_rows.rows(
        "SELECT revision_no, reason, actor_user_id FROM case_revisions "
        "WHERE case_id='v1' ORDER BY revision_no"
    )[-1] == (3, "确认保留", "u1")

    before = repository_rows.rows(
        "SELECT visible, deleted_at, revision FROM video_cases WHERE id='v1'"
    )
    audits = repository_rows.count("case_revisions")
    with pytest.raises(DomainError) as exc_info:
        repository.restore("v1", 2, "过期恢复", "u1")
    assert exc_info.value.code == "revision_conflict"
    assert (
        repository_rows.rows("SELECT visible, deleted_at, revision FROM video_cases WHERE id='v1'")
        == before
    )
    assert repository_rows.count("case_revisions") == audits


def test_store_collection_four_tables_parent_mapping_and_natural_key_replay(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """????????????????????????"""
    repository = CaseRepository(repository_factory, fixed_clock)
    command = _command("collection", transcript="??", transcript_source="OFFICIAL")
    comments = (
        RecordedComment(
            external_comment_id="child",
            video_ref="v",
            parent_external_comment_id="parent",
            author_hash="h2",
            content="?",
            like_count=2,
            published_at=None,
            collected_at=command.collected_at,
        ),
        RecordedComment(
            external_comment_id="parent",
            video_ref="v",
            parent_external_comment_id=None,
            author_hash="h1",
            content="?",
            like_count=1,
            published_at=None,
            collected_at=command.collected_at,
        ),
        RecordedComment(
            external_comment_id="orphan",
            video_ref="v",
            parent_external_comment_id="missing",
            author_hash="h3",
            content="??",
            like_count=0,
            published_at=None,
            collected_at=command.collected_at,
        ),
    )
    segments = (TranscriptSegment(seq=0, start_ms=0, end_ms=10, text="??", source="OFFICIAL"),)
    result = repository.store_collection(command, (" Tag ", "tag", "Two"), comments, segments)
    assert (result.case_id, result.duplicate) == ("collection", False)
    assert repository_rows.rows(
        "SELECT tag,normalized_tag FROM video_tags "
        "WHERE case_id='collection' ORDER BY normalized_tag"
    ) == [(" Tag ", "tag"), ("Two", "two")]
    assert repository_rows.rows(
        "SELECT child.external_comment_id, parent.external_comment_id "
        "FROM video_comments AS child LEFT JOIN video_comments AS parent "
        "ON parent.id = child.parent_id WHERE child.case_id = 'collection' "
        "ORDER BY child.external_comment_id"
    ) == [("child", "parent"), ("orphan", None), ("parent", None)]
    assert repository_rows.rows(
        "SELECT seq,start_ms,end_ms,text,source FROM transcript_segments WHERE case_id='collection'"
    ) == [(0, 0, 10, "??", "OFFICIAL")]
    before = [
        repository_rows.count(t)
        for t in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ]
    replay = repository.store_collection(
        _command("other", external_id=command.external_id), ("x",), (), ()
    )
    assert (replay.case_id, replay.duplicate) == ("collection", True)
    assert [
        repository_rows.count(t)
        for t in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ] == before


def test_store_collection_none_segments_and_duplicate_comment_roll_back(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """NONE???????????ID????????"""
    repository = CaseRepository(repository_factory, fixed_clock)
    command = _command("none")
    repository.store_collection(command, (), (), ())
    assert repository_rows.count("transcript_segments") == 0
    before = [
        repository_rows.count(t)
        for t in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ]
    comments = tuple(
        RecordedComment(
            external_comment_id="same",
            video_ref="v",
            parent_external_comment_id=None,
            author_hash="h",
            content="x",
            like_count=0,
            published_at=None,
            collected_at=command.collected_at,
        )
        for _ in range(2)
    )
    with pytest.raises(DomainError) as exc_info:
        repository.store_collection(_command("bad"), (), comments, ())
    assert exc_info.value.code == "invalid_external_content"
    assert [
        repository_rows.count(t)
        for t in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ] == before


def test_bg05_daily_quota_counts_utc_window_and_rolls_back_children(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """同一 UTC 日内原子重计，昨天与重复项不占今日额度。"""
    repository = CaseRepository(repository_factory, fixed_clock)
    start = datetime(2026, 9, 10, tzinfo=UTC)
    end = datetime(2026, 9, 11, tzinfo=UTC)
    repository.store_collection(
        _command("yesterday", collected_at=datetime(2026, 9, 9, 23, 59, tzinfo=UTC)),
        (), (), (), daily_window_start=start, daily_window_end=end, daily_limit=1,
    )
    assert repository.count_daily_collections("bilibili", start, end) == 0
    repository.store_collection(
        _command("today"), ("标签",), (), (),
        daily_window_start=start, daily_window_end=end, daily_limit=1,
    )
    assert repository.count_daily_collections("bilibili", start, end) == 1
    replay = repository.store_collection(
        _command("replay", external_id="external-today"), (), (), (),
        daily_window_start=start, daily_window_end=end, daily_limit=1,
    )
    assert replay.duplicate is True
    with pytest.raises(DomainError, match="daily_collection_limit_reached"):
        repository.store_collection(
            _command("overflow"), ("不应保存",), (), (),
            daily_window_start=start, daily_window_end=end, daily_limit=1,
        )
    assert repository_rows.count("video_cases") == 2
    assert repository_rows.count("video_tags") == 1


def test_bg05_two_connections_compete_for_last_daily_slot(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """不同 BVID 并发写入最后一格，只允许一个事务提交。"""
    start = datetime(2026, 9, 10, tzinfo=UTC)
    end = datetime(2026, 9, 11, tzinfo=UTC)

    def collect(case_id: str) -> str:
        """每个线程用独立真 Session 保存一份案例。"""
        repository = CaseRepository(repository_factory, fixed_clock)
        try:
            repository.store_collection(
                _command(case_id), ("标签",), (), (),
                daily_window_start=start, daily_window_end=end, daily_limit=1,
            )
            return "SUCCESS"
        except DomainError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(collect, ("race-daily-a", "race-daily-b")))
    assert sorted(results) == ["SUCCESS", "daily_collection_limit_reached"]
    assert repository_rows.count("video_cases") == 1
    assert repository_rows.count("video_tags") == 1


def test_store_collection_two_connection_race_returns_one_winner(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """两个独立连接竞争同一自然键时只提交一份四表证据。"""
    command = _command("race-a", external_id="shared-race-id")
    barrier = Barrier(2)
    initial_lookups = 0
    connection_ids: set[int] = set()

    def synchronize_lookup(
        connection: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        nonlocal initial_lookups
        if "FROM video_cases" in statement and "platform" in statement and initial_lookups < 2:
            initial_lookups += 1
            connection_ids.add(id(connection))
            barrier.wait(timeout=10)

    event.listen(repository_db, "before_cursor_execute", synchronize_lookup)
    try:
        def collect(case_id: str) -> Any:
            repository = CaseRepository(repository_factory, fixed_clock)
            return repository.store_collection(
                _command(case_id, external_id=command.external_id),
                ("tag-one", "tag-two"),
                (
                    RecordedComment(
                        external_comment_id="comment-one",
                        video_ref="race",
                        parent_external_comment_id=None,
                        author_hash="author-hash",
                        content="comment body",
                        like_count=1,
                        published_at=None,
                        collected_at=command.collected_at,
                    ),
                ),
                (
                    TranscriptSegment(
                        seq=0, start_ms=0, end_ms=10, text="segment text", source="OFFICIAL"
                    ),
                ),
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(collect, ("race-a", "race-b")))
    finally:
        event.remove(repository_db, "before_cursor_execute", synchronize_lookup)

    assert initial_lookups == 2
    assert len(connection_ids) == 2
    assert sum(not result.duplicate for result in results) == 1
    assert sum(result.duplicate for result in results) == 1
    winner_id = next(result.case_id for result in results if not result.duplicate)
    assert all(result.case_id == winner_id for result in results)
    assert [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ] == [1, 2, 1, 1]
    assert (
        repository_rows.scalar("SELECT count(DISTINCT normalized_tag) FROM video_tags") == 2
    )
    assert (
        repository_rows.scalar("SELECT count(DISTINCT external_comment_id) FROM video_comments")
        == 1
    )
    assert repository_rows.scalar("SELECT count(DISTINCT seq) FROM transcript_segments") == 1


def test_store_collection_tag_constraint_failure_rolls_back_without_leaking_input(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """标签表约束失败时四表均回滚且错误语义不暴露采集原文。"""
    with repository_db.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER reject_collection_tag BEFORE INSERT ON video_tags "
                "BEGIN SELECT RAISE(ABORT, 'tag constraint rejected'); END"
            )
        )
    before = [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ]
    sensitive = ("private-tag-raw", "private-comment-body", "https://private.invalid/video")
    comment = RecordedComment(
        external_comment_id="comment-tag-failure",
        video_ref="v",
        parent_external_comment_id=None,
        author_hash="h",
        content=sensitive[1],
        like_count=0,
        published_at=None,
        collected_at=_command("tag-failure").collected_at,
    )
    with pytest.raises(DomainError) as exc_info:
        CaseRepository(repository_factory, fixed_clock).store_collection(
            _command("tag-failure", canonical_url=sensitive[2]),
            (sensitive[0],),
            (comment,),
            (
                TranscriptSegment(
                    seq=0, start_ms=0, end_ms=10, text="safe segment", source="OFFICIAL"
                ),
            ),
        )
    assert exc_info.value.code == "invalid_external_content"
    assert not any(value in str(exc_info.value) for value in sensitive)
    assert [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ] == before


def test_store_collection_duplicate_comment_constraint_rolls_back_without_leaking_input(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """评论外部ID唯一约束失败时不留下案例或证据且错误不含原文。"""
    before = [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ]
    command = _command("comment-failure", canonical_url="https://private.invalid/comment")
    comments = tuple(
        RecordedComment(
            external_comment_id="duplicate-external-comment",
            video_ref="v",
            parent_external_comment_id=None,
            author_hash="h",
            content="private-comment-body",
            like_count=0,
            published_at=None,
            collected_at=command.collected_at,
        )
        for _ in range(2)
    )
    with pytest.raises(DomainError) as exc_info:
        CaseRepository(repository_factory, fixed_clock).store_collection(
            command,
            ("private-tag-raw",),
            comments,
            (
                TranscriptSegment(
                    seq=0, start_ms=0, end_ms=10, text="safe segment", source="OFFICIAL"
                ),
            ),
        )
    assert exc_info.value.code == "invalid_external_content"
    assert not any(
        value in str(exc_info.value)
        for value in ("private-comment-body", "private-tag-raw", "https://private.invalid/comment")
    )
    assert [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ] == before


def test_store_collection_duplicate_segment_sequence_rolls_back_without_leaking_input(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """字幕seq唯一约束失败时四表均回滚且错误不含评论、标签或URL。"""
    before = [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ]
    command = _command("segment-failure", canonical_url="https://private.invalid/segment")
    with pytest.raises(DomainError) as exc_info:
        CaseRepository(repository_factory, fixed_clock).store_collection(
            command,
            ("private-tag-raw",),
            (
                RecordedComment(
                    external_comment_id="comment-segment-failure",
                    video_ref="v",
                    parent_external_comment_id=None,
                    author_hash="h",
                    content="private-comment-body",
                    like_count=0,
                    published_at=None,
                    collected_at=command.collected_at,
                ),
            ),
            (
                TranscriptSegment(seq=0, start_ms=0, end_ms=10, text="first", source="OFFICIAL"),
                TranscriptSegment(seq=0, start_ms=10, end_ms=20, text="second", source="OFFICIAL"),
            ),
        )
    assert exc_info.value.code == "invalid_external_content"
    assert not any(
        value in str(exc_info.value)
        for value in ("private-comment-body", "private-tag-raw", "https://private.invalid/segment")
    )
    assert [
        repository_rows.count(table)
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments")
    ] == before


def test_card21g_ingestion_creates_real_initial_revision(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """add 与 store_collection 初次入库都写真实首版修订，系统人按需建立。"""
    repository = CaseRepository(repository_factory, fixed_clock)

    # add 路径：无标签
    created = repository.add(_command("card21g-add", title="加标题", transcript="正文"))
    assert created.revision == 1
    _assert_card21g_initial_revision(repository_rows, "card21g-add", expected_tags=[])

    # store_collection 路径：标签归一去重后保存
    result = repository.store_collection(
        _command("card21g-collect", title="集标题", transcript="集正文", transcript_source="OFFICIAL"),
        (" Tag ", "tag", "Two"),
        (),
        (TranscriptSegment(seq=0, start_ms=0, end_ms=10, text="一段", source="OFFICIAL"),),
    )
    assert (result.case_id, result.duplicate) == ("card21g-collect", False)
    _assert_card21g_initial_revision(repository_rows, "card21g-collect", expected_tags=[" Tag ", "Two"])

    # 系统人角色与不可登录标记
    assert repository_rows.rows(
        "SELECT role, status, password_hash FROM users WHERE id='system-case-ingestion-v1'"
    ) == [("USER", "disabled", "!system-case-ingestion-no-login!")]
    # 无类目/术语附带写入
    assert repository_rows.count("content_categories") == 0
    assert repository_rows.count("psych_terms") == 0


def _assert_card21g_initial_revision(
    repository_rows: RepositoryRows, case_id: str, expected_tags: list[str]
) -> None:
    """核对首版修订的物理形状：UUID主键、before={}、after完整快照、reason/actor。"""
    rows = repository_rows.rows(
        "SELECT id, case_id, revision_no, before_json, after_json, reason, actor_user_id "
        "FROM case_revisions WHERE case_id=:case_id ORDER BY revision_no",
        case_id=case_id,
    )
    assert len(rows) == 1
    revision_id, rev_case_id, revision_no, before_json, after_json, reason, actor = rows[0]
    assert re.fullmatch(r"[0-9a-f]{32}", revision_id)
    assert revision_id not in ("1", case_id)
    assert (rev_case_id, revision_no) == (case_id, 1)
    assert before_json == "{}"
    assert reason == "首次入库"
    assert actor == "system-case-ingestion-v1"
    snapshot = json.loads(after_json)
    assert snapshot["tags"] == expected_tags
    assert snapshot["revision"] == 1
    assert snapshot["analysis_stale"] is False
    # 主案例当前无分析、未失效
    assert repository_rows.rows(
        "SELECT revision, current_analysis_id, analysis_stale FROM video_cases WHERE id=:case_id",
        case_id=case_id,
    ) == [(1, None, 0)]


def test_card21g_initial_revision_is_atomic(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    fixed_clock: FixedClock,
) -> None:
    """子表事务内约束失败时主行、首版与新系统人全部回滚，错误码不暴露原文。"""
    # 为什么：用触发器在事务内（而非 comment_ids 事务前去重）制造失败，才能证明
    # 首版修订与新系统人随主行一起回滚，而非根本没走到建修订的逻辑。
    with repository_db.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER reject_card21g_tag BEFORE INSERT ON video_tags "
                "BEGIN SELECT RAISE(ABORT, 'card21g tag rejected'); END"
            )
        )
    repository = CaseRepository(repository_factory, fixed_clock)
    command = _command("card21g-atomic", canonical_url="https://private.invalid/atomic")
    sensitive = ("private-tag-raw", "private-comment-body", "https://private.invalid/atomic")
    before = [
        repository_rows.count(table)
        for table in (
            "video_cases",
            "video_tags",
            "video_comments",
            "transcript_segments",
            "case_revisions",
            "users",
        )
    ]
    with pytest.raises(DomainError) as exc_info:
        repository.store_collection(
            command,
            (sensitive[0],),
            (
                RecordedComment(
                    external_comment_id="comment-atomic-failure",
                    video_ref="v",
                    parent_external_comment_id=None,
                    author_hash="h",
                    content=sensitive[1],
                    like_count=0,
                    published_at=None,
                    collected_at=command.collected_at,
                ),
            ),
            (
                TranscriptSegment(
                    seq=0, start_ms=0, end_ms=10, text="safe segment", source="OFFICIAL"
                ),
            ),
        )
    assert exc_info.value.code == "invalid_external_content"
    assert not any(value in str(exc_info.value) for value in sensitive)
    assert [
        repository_rows.count(table)
        for table in (
            "video_cases",
            "video_tags",
            "video_comments",
            "transcript_segments",
            "case_revisions",
            "users",
        )
    ] == before
