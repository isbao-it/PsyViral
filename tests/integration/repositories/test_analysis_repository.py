"""AnalysisRepository 的真实 SQLite 输入、回放与事务集成测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import (
    AnalysisCategoryLabel,
    AnalysisConclusion,
    AnalysisSource,
    AnalysisTermLabel,
    AnalyzeCaseCommand,
    CaseAnalysisInput,
    DomainError,
    EvidenceRef,
    StructuredCaseAnalysis,
)
from app.repositories.cases import AnalysisRepository
from tests.integration.repositories.conftest import NOW, RepositoryRows

PUBLISHED_AT = datetime(2026, 9, 18, 8, tzinfo=UTC)


def _seed_case(rows: RepositoryRows, case_id: str = "case-1", **overrides: Any) -> None:
    """插入一个可分析案例，调用方可覆盖三态或元数据字段。"""
    values: dict[str, Any] = {
        "id": case_id,
        "platform": "bilibili",
        "external_id": f"external-{case_id}",
        "canonical_url": f"https://example.invalid/{case_id}",
        "title": "案例标题",
        "author": "案例作者",
        "description": "案例简介",
        "transcript": "案例全文",
        "transcript_source": "subtitle",
        "published_at": PUBLISHED_AT,
        "collected_at": NOW,
        "views": 120,
        "likes": 12,
        "visible": 1,
        "revision": 1,
        "analysis_stale": 1,
    }
    values.update(overrides)
    rows.insert("video_cases", **values)


def _seed_revision(
    rows: RepositoryRows,
    case_id: str = "case-1",
    revision_no: int = 1,
    *,
    after: dict[str, object] | None = None,
) -> None:
    """插入一条案例修订快照，保证修订证据来自真实表行。"""
    rows.insert(
        "case_revisions",
        id=f"revision-{case_id}-{revision_no}",
        case_id=case_id,
        revision_no=revision_no,
        before_json="{}",
        after_json=json.dumps(after or {}, ensure_ascii=False),
        reason="测试修订",
        actor_user_id="reviewer",
    )


def _seed_term(
    rows: RepositoryRows,
    term_id: str,
    status: str,
    *,
    approved: bool = False,
) -> None:
    """插入指定状态的心理词；ACTIVE 行同时满足数据库批准约束。"""
    rows.insert(
        "psych_terms",
        id=term_id,
        canonical_name=f"词-{term_id}",
        normalized_name=f"normalized-{term_id}",
        definition=f"定义-{term_id}",
        status=status,
        source="SEED",
        approved_at=NOW if approved else None,
        approved_by="reviewer" if approved else None,
    )


def _analysis_input(case_id: str = "case-1", revision: int = 1) -> CaseAnalysisInput:
    """构造保存路径所需的最小冻结输入。"""
    return CaseAnalysisInput(
        case_id=case_id,
        revision=revision,
        sources=(
            AnalysisSource(
                kind="METADATA",
                source_id=case_id,
                field="title",
                value="案例标题",
            ),
        ),
        active_terms=(),
        active_categories=(),
    )


def _analysis(
    *,
    category_ids: tuple[str, ...] = (),
    term_ids: tuple[str, ...] = (),
) -> StructuredCaseAnalysis:
    """构造引用案例标题证据的结构化分析。"""
    evidence = (EvidenceRef(kind="METADATA", source_id="case-1", field="title"),)
    return StructuredCaseAnalysis(
        summary="结构化摘要",
        conclusions=(AnalysisConclusion(text="结论", confidence=0.8, evidence=evidence),),
        categories=tuple(
            AnalysisCategoryLabel(category_id=category_id, confidence=0.7, evidence=evidence)
            for category_id in category_ids
        ),
        term_labels=tuple(
            AnalysisTermLabel(term_id=term_id, confidence=0.9, evidence=evidence)
            for term_id in term_ids
        ),
    )


def _command(job_id: str, case_id: str = "case-1") -> AnalyzeCaseCommand:
    """构造稳定的分析保存命令。"""
    return AnalyzeCaseCommand(
        case_id=case_id,
        expected_revision=1,
        job_id=job_id,
        idempotency_key=f"external-{job_id}",
    )


def _save(
    repository: AnalysisRepository,
    job_id: str,
    *,
    analysis_input: CaseAnalysisInput | None = None,
    analysis: StructuredCaseAnalysis | None = None,
    input_hash: str | None = None,
    scope_key: str | None = None,
):
    """经生产仓储保存一次固定时间的分析，减少断言中的样板参数。"""
    return repository.save_case_analysis(
        _command(job_id),
        analysis_input or _analysis_input(),
        analysis or _analysis(),
        input_hash or f"hash-{job_id}",
        scope_key or f"case-analysis:case-1:r1:{job_id}",
        NOW,
    )


@pytest.mark.parametrize(
    ("seed", "expected_revision", "code"),
    [
        (None, 1, "not_found"),
        ({"revision": 2}, 1, "revision_conflict"),
        ({"visible": 0, "deleted_at": NOW}, 1, "invalid_case_state"),
    ],
)
def test_load_analysis_input_rejects_missing_stale_and_deleted_cases(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
    seed: dict[str, object] | None,
    expected_revision: int,
    code: str,
) -> None:
    """不存在、过期修订和软删案例必须在读取证据前稳定拒绝。"""
    if seed is not None:
        _seed_case(repository_rows, **seed)

    repository = AnalysisRepository(repository_factory)
    with pytest.raises(DomainError, match=code) as captured:
        repository.load_analysis_input("case-1", expected_revision)

    assert captured.value.code == code


def test_load_analysis_input_returns_ordered_nonblank_sources_and_active_options(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """三类证据、修订快照及批准候选必须按冻结顺序和过滤规则返回。"""
    repository_rows.user("reviewer")
    _seed_case(repository_rows)
    _seed_revision(
        repository_rows,
        after={
            "title": "修订标题",
            "tags": ["修订甲", "修订乙"],
            "transcript": "修订全文",
            "description": "修订简介",
            "published_at": "2026-09-18T08:00:00+00:00",
            "views": 321,
            "likes": 45,
        },
    )
    repository_rows.insert("video_tags", case_id="case-1", tag="乙", normalized_tag="b")
    repository_rows.insert("video_tags", case_id="case-1", tag="甲", normalized_tag="a")
    for segment_id, seq, text in (
        ("segment-2", 2, "第二段"),
        ("segment-blank", 1, "  \t"),
        ("segment-1", 0, "第一段"),
    ):
        repository_rows.insert(
            "transcript_segments",
            id=segment_id,
            case_id="case-1",
            seq=seq,
            start_ms=seq * 1000,
            end_ms=(seq + 1) * 1000,
            text=text,
            source="subtitle",
        )
    for comment_id, content in (
        ("comment-z", "第二条评论"),
        ("comment-blank", "\n  "),
        ("comment-a", "第一条评论"),
    ):
        repository_rows.insert(
            "video_comments",
            id=comment_id,
            case_id="case-1",
            external_comment_id=f"external-{comment_id}",
            content=content,
            like_count=0,
            collected_at=NOW,
        )
    for term_id, status, approved in (
        ("term-z", "ACTIVE", True),
        ("term-a", "ACTIVE", True),
        ("term-candidate", "CANDIDATE", False),
        ("term-rejected", "REJECTED", False),
        ("term-merged", "MERGED", False),
    ):
        _seed_term(repository_rows, term_id, status, approved=approved)
    repository_rows.insert(
        "content_categories", id="category-z", name="职场", definition="职场内容", active=1
    )
    repository_rows.insert(
        "content_categories", id="category-a", name="成长", definition="成长内容", active=1
    )
    repository_rows.insert(
        "content_categories", id="category-off", name="停用", definition="停用内容", active=0
    )

    result = AnalysisRepository(repository_factory).load_analysis_input("case-1", 1)

    assert result.case_id == "case-1"
    assert result.revision == 1
    case_metadata = [
        source
        for source in result.sources
        if source.kind == "METADATA" and source.source_id == "case-1"
    ]
    assert [source.field for source in case_metadata] == [
        "title",
        "description",
        "author",
        "platform",
        "published_at",
        "collected_at",
        "views",
        "likes",
        "transcript_source",
        "tags",
    ]
    assert case_metadata[-1].value == '["甲","乙"]'
    assert [
        (source.source_id, source.value)
        for source in result.sources
        if source.kind == "TRANSCRIPT_SEGMENT"
    ] == [("segment-1", "第一段"), ("segment-2", "第二段")]
    assert [
        (source.source_id, source.value)
        for source in result.sources
        if source.kind == "COMMENT"
    ] == [("comment-a", "第一条评论"), ("comment-z", "第二条评论")]
    revision_metadata = [
        source for source in result.sources if source.source_id == "revision-case-1-1"
    ]
    assert [source.field for source in revision_metadata] == [
        "title",
        "tags",
        "transcript",
        "description",
        "published_at",
        "views",
        "likes",
    ]
    assert revision_metadata[1].value == '["修订甲", "修订乙"]'
    assert [option.term_id for option in result.active_terms] == ["term-a", "term-z"]
    assert [option.category_id for option in result.active_categories] == [
        "category-a",
        "category-z",
    ]


def test_load_analysis_input_skips_blank_metadata_tags_and_missing_revision(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """空白元数据、无标签和无当前修订快照不得伪造证据。"""
    _seed_case(
        repository_rows,
        title="   ",
        description="\t",
        author="\n",
        transcript_source="  ",
        published_at=None,
        views=None,
        likes=None,
    )

    result = AnalysisRepository(repository_factory).load_analysis_input("case-1", 1)

    assert [(source.source_id, source.field) for source in result.sources] == [
        ("case-1", "platform"),
        ("case-1", "collected_at"),
    ]


def test_save_and_get_replay_persist_rows_and_activate_current_pointer(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """成功保存必须原子追加分析、分类、词标签并可按作用域回放。"""
    repository_rows.user("reviewer")
    _seed_case(repository_rows)
    _seed_term(repository_rows, "term-a", "ACTIVE", approved=True)
    repository_rows.insert(
        "content_categories", id="category-a", name="成长", definition="成长内容", active=1
    )
    repository = AnalysisRepository(repository_factory)
    analysis = _analysis(category_ids=("category-a",), term_ids=("term-a",))

    result = _save(repository, "job-success", analysis=analysis)

    assert result.case_id == "case-1"
    assert result.version_no == 1
    assert result.source_case_revision == 1
    assert result.input_hash == "hash-job-success"
    assert result.current_analysis_id == result.analysis_id
    assert result.analysis_stale is False
    assert result.replayed is False
    assert repository_rows.rows(
        "SELECT case_id, version_no, source_case_revision, input_hash, status, job_id "
        "FROM case_analyses"
    ) == [("case-1", 1, 1, "hash-job-success", "SUCCESS", "job-success")]
    assert repository_rows.rows(
        "SELECT case_id, category_id, confidence, source, analysis_id FROM case_categories"
    ) == [("case-1", "category-a", 0.7, "LLM", result.analysis_id)]
    assert repository_rows.rows(
        "SELECT case_id, term_id, confidence, source, analysis_id FROM case_term_labels"
    ) == [("case-1", "term-a", 0.9, "LLM", result.analysis_id)]
    assert repository_rows.rows(
        "SELECT current_analysis_id, analysis_stale FROM video_cases WHERE id='case-1'"
    ) == [(result.analysis_id, 0)]
    assert repository_rows.rows(
        "SELECT status, finished_at FROM job_runs WHERE id='job-success'"
    ) == [("SUCCESS", NOW.isoformat())]

    replay = repository.get_analysis_replay("case-analysis:case-1:r1:job-success")
    assert replay is not None
    assert replay == result.model_copy(update={"replayed": True})
    assert repository.get_analysis_replay("missing-scope") is None


def test_save_replays_same_job_and_rejects_both_idempotency_mismatches(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """同任务同载荷只回放，作用域或载荷变化均透传幂等冲突且零新增。"""
    _seed_case(repository_rows)
    repository = AnalysisRepository(repository_factory)
    first = _save(repository, "job-idempotent")
    before = tuple(
        repository_rows.count(table)
        for table in ("job_runs", "case_analyses", "case_categories", "case_term_labels")
    )

    replay = _save(repository, "job-idempotent")
    assert replay == first.model_copy(update={"replayed": True})
    with pytest.raises(DomainError, match="analysis_idempotency_conflict") as scope_error:
        _save(repository, "job-idempotent", scope_key="different-scope")
    assert scope_error.value.code == "analysis_idempotency_conflict"
    assert scope_error.value.__cause__ is None
    with pytest.raises(DomainError, match="analysis_idempotency_conflict") as hash_error:
        _save(repository, "job-idempotent", input_hash="different-hash")
    assert hash_error.value.code == "analysis_idempotency_conflict"
    assert hash_error.value.__cause__ is None
    assert tuple(
        repository_rows.count(table)
        for table in ("job_runs", "case_analyses", "case_categories", "case_term_labels")
    ) == before
    assert repository_rows.scalar(
        "SELECT current_analysis_id FROM video_cases WHERE id='case-1'"
    ) == first.analysis_id


def test_save_keeps_old_pointer_when_source_revision_is_no_longer_current(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """保存期间修订变化只能追加历史分析，不能替换已有当前指针。"""
    _seed_case(repository_rows, revision=2)
    repository = AnalysisRepository(repository_factory)
    current = _save(repository, "job-current", analysis_input=_analysis_input(revision=2))

    stale = _save(repository, "job-stale", analysis_input=_analysis_input(revision=1))

    assert stale.version_no == 2
    assert stale.source_case_revision == 1
    assert stale.current_analysis_id is None
    assert stale.analysis_stale is True
    assert repository_rows.rows(
        "SELECT current_analysis_id, analysis_stale FROM video_cases WHERE id='case-1'"
    ) == [(current.analysis_id, 0)]
    assert repository_rows.rows(
        "SELECT version_no, source_case_revision FROM case_analyses ORDER BY version_no"
    ) == [(1, 2), (2, 1)]


def test_save_integrity_error_rolls_back_all_rows_and_preserves_error_chain(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """标签唯一约束失败必须包装稳定错误、保留 cause 并撤销整笔事务。"""
    _seed_case(repository_rows)
    repository_rows.insert(
        "content_categories", id="category-a", name="成长", definition="成长内容", active=1
    )
    repository = AnalysisRepository(repository_factory)
    current = _save(repository, "job-current")
    before = tuple(
        repository_rows.count(table)
        for table in ("job_runs", "case_analyses", "case_categories", "case_term_labels")
    )
    duplicate_categories = _analysis(category_ids=("category-a", "category-a"))

    with pytest.raises(DomainError, match="analysis_persistence_failed") as captured:
        _save(repository, "job-broken", analysis=duplicate_categories)

    assert captured.value.code == "analysis_persistence_failed"
    assert isinstance(captured.value.__cause__, IntegrityError)
    assert tuple(
        repository_rows.count(table)
        for table in ("job_runs", "case_analyses", "case_categories", "case_term_labels")
    ) == before
    assert repository_rows.rows(
        "SELECT current_analysis_id, analysis_stale FROM video_cases WHERE id='case-1'"
    ) == [(current.analysis_id, 0)]
