"""M-02词库查询与最大PUBLISHED四周聚合测试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import DomainError, PsychTerm, TermHeat
from app.repositories import LexiconRepository
from tests.integration.repositories.conftest import RepositoryRows


def _seed_cluster(rows: RepositoryRows, cluster_id: str) -> None:
    """插入一个供正式词与统计快照共同引用的词簇。"""
    rows.insert(
        "term_clusters",
        id=cluster_id,
        representative_name=cluster_id,
        normalized_key=cluster_id,
    )


def _seed_term(
    rows: RepositoryRows,
    term_id: str,
    cluster_id: str | None,
    status: str = "ACTIVE",
) -> None:
    """插入一个指定状态的正式词记录。"""
    rows.insert(
        "psych_terms",
        id=term_id,
        canonical_name=term_id,
        normalized_name=term_id,
        definition=f"definition-{term_id}",
        status=status,
        source="SEED",
        cluster_id=cluster_id,
        approved_at=datetime(2026, 8, 1, tzinfo=UTC) if status == "ACTIVE" else None,
        approved_by="u1" if status == "ACTIVE" else None,
    )


def _seed_statistics_set(
    rows: RepositoryRows,
    set_id: str,
    window_end: datetime,
    revision: int,
    status: str = "PUBLISHED",
    manifest_hash: str | None = "a" * 64,
) -> None:
    """插入一个四周统计集合头。"""
    rows.insert(
        "statistics_sets",
        id=set_id,
        run_id="run-main",
        window_start=window_end - timedelta(days=28),
        window_end=window_end,
        stats_revision=revision,
        eligibility_revision=1,
        rules_json="{}",
        manifest_hash=manifest_hash,
        status=status,
    )


def _seed_snapshot(
    rows: RepositoryRows,
    set_id: str,
    cluster_id: str,
    week_start: datetime,
    occurrence_count: int,
    document_count: int,
    revision: int,
    *,
    link: bool = True,
) -> None:
    """插入快照，并可选择是否把它纳入指定统计集合。"""
    snapshot_id = f"snap-{set_id}-{cluster_id}-{week_start.date()}"
    rows.insert(
        "term_frequency_snapshots",
        id=snapshot_id,
        cluster_id=cluster_id,
        week_start=week_start,
        occurrence_count=occurrence_count,
        document_count=document_count,
        representative_name=cluster_id,
        computed_at=datetime(2026, 9, 14, tzinfo=UTC),
        stats_revision=revision,
        eligibility_revision=1,
    )
    if link:
        rows.insert(
            "statistics_set_snapshots",
            statistics_set_id=set_id,
            cluster_id=cluster_id,
            week_start=week_start,
            snapshot_id=snapshot_id,
        )


def _seed_lexicon_graph(rows: RepositoryRows) -> None:
    """建立ACTIVE词、干扰状态、alias与多个统计修订的完整图。"""
    rows.user("u1")
    rows.insert(
        "weekly_lexicon_runs",
        id="run-main",
        week_start=datetime(2026, 9, 7, tzinfo=UTC),
        week_end=datetime(2026, 9, 14, tzinfo=UTC),
        pipeline_version="test-v1",
        status="SUCCESS",
    )
    for cluster_id in ("cluster-a", "cluster-b", "cluster-c", "cluster-d"):
        _seed_cluster(rows, cluster_id)
    for term_id, cluster_id in (
        ("term-a", "cluster-a"),
        ("term-b", "cluster-b"),
        ("term-c", "cluster-c"),
        ("term-d", "cluster-d"),
        ("term-zero", None),
    ):
        _seed_term(rows, term_id, cluster_id)
    _seed_term(rows, "term-candidate", None, "CANDIDATE")
    _seed_term(rows, "term-rejected", None, "REJECTED")
    _seed_term(rows, "term-merged", None, "MERGED")
    rows.insert(
        "psych_synonyms",
        id="alias-1",
        term_id="term-a",
        alias="好奇心",
        normalized_alias="好奇心",
    )
    rows.insert(
        "psych_synonyms",
        id="alias-2",
        term_id="term-a",
        alias="求知欲",
        normalized_alias="求知欲",
    )
    rows.insert(
        "psych_synonyms",
        id="alias-candidate",
        term_id="term-candidate",
        alias="未审核",
        normalized_alias="未审核",
    )

    september_end = datetime(2026, 9, 14, tzinfo=UTC)
    _seed_statistics_set(rows, "set-low", september_end, 1)
    _seed_statistics_set(rows, "set-high", september_end, 2)
    _seed_statistics_set(
        rows, "set-building", september_end, 3, status="BUILDING", manifest_hash=None
    )
    _seed_statistics_set(rows, "set-blank", september_end, 4, manifest_hash="   ")
    valid_weeks = [
        datetime(2026, 8, 17, tzinfo=UTC) + timedelta(days=7 * index) for index in range(4)
    ]
    for set_id, revision in (("set-low", 1), ("set-high", 2)):
        for week, occurrence, documents in zip(
            valid_weeks, (1, 2, 3, 4), (1, 1, 2, 3), strict=True
        ):
            _seed_snapshot(rows, set_id, "cluster-a", week, occurrence, documents, revision)
        for week in valid_weeks:
            _seed_snapshot(rows, set_id, "cluster-b", week, 0, 0, revision)
    _seed_snapshot(
        rows,
        "set-high",
        "cluster-a",
        datetime(2026, 8, 10, tzinfo=UTC),
        100,
        100,
        2,
        link=False,
    )
    _seed_snapshot(rows, "set-low", "cluster-d", valid_weeks[0], 2, 1, 1)
    _seed_snapshot(rows, "set-high", "cluster-d", valid_weeks[0], 9, 4, 2)

    earlier_end = datetime(2026, 9, 7, tzinfo=UTC)
    _seed_statistics_set(rows, "set-earlier", earlier_end, 5)
    for index, (occurrence, documents) in enumerate(((100, 100), (1, 1), (2, 1), (3, 2))):
        _seed_snapshot(
            rows,
            "set-earlier",
            "cluster-a",
            datetime(2026, 8, 10, tzinfo=UTC) + timedelta(days=index * 7),
            occurrence,
            documents,
            5,
        )

    january_end = datetime(2026, 1, 5, tzinfo=UTC)
    _seed_statistics_set(rows, "set-cross-year", january_end, 6)
    cross_year_weeks = [
        datetime(2025, 12, 8, tzinfo=UTC) + timedelta(days=7 * index) for index in range(4)
    ]
    for week, occurrence in zip(cross_year_weeks, (1, 2, 3, 4), strict=True):
        _seed_snapshot(rows, "set-cross-year", "cluster-c", week, occurrence, 1, 6)
    _seed_snapshot(
        rows,
        "set-cross-year",
        "cluster-c",
        datetime(2025, 12, 1, tzinfo=UTC),
        100,
        100,
        6,
        link=False,
    )


def test_active_term_filter_and_alias_resolution(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """只返回已批准ACTIVE词，alias只直指一个ACTIVE正式词。"""
    _seed_lexicon_graph(repository_rows)
    repository = LexiconRepository(repository_factory)

    terms = repository.list_active_terms()
    assert {term.id for term in terms} == {"term-a", "term-b", "term-c", "term-d", "term-zero"}
    assert all(isinstance(term, PsychTerm) for term in terms)
    assert repository.resolve_alias("好奇心") == "term-a"
    assert repository.resolve_alias("求知欲") == "term-a"
    assert repository.resolve_alias("未审核") is None
    assert repository.resolve_alias("unknown") is None

    with pytest.raises(IntegrityError):
        repository_rows.insert(
            "psych_terms",
            id="invalid-active",
            canonical_name="invalid",
            normalized_name="invalid",
            definition="invalid",
            status="ACTIVE",
            source="SEED",
        )


def test_four_week_heat_exact_boundaries_zero_bucket_and_cross_year(
    repository_factory: sessionmaker[Session],
    repository_rows: RepositoryRows,
) -> None:
    """四周聚合必须按UTC锚点选择同窗口最大可发布修订。"""
    _seed_lexicon_graph(repository_rows)
    repository = LexiconRepository(repository_factory)

    anchored = {
        item.term_id: (item.occurrence_count, item.document_count)
        for item in repository.aggregate_four_week_heat(datetime(2026, 9, 14, tzinfo=UTC))
    }
    assert anchored["term-a"] == (10, 7)
    assert anchored["term-b"] == (0, 0)
    assert anchored["term-d"] == (9, 4)
    assert anchored["term-zero"] == (0, 0)
    assert list(anchored) == sorted(anchored)
    assert all(
        isinstance(item, TermHeat)
        for item in repository.aggregate_four_week_heat(datetime(2026, 9, 14, tzinfo=UTC))
    )

    midweek = {
        item.term_id: item.occurrence_count
        for item in repository.aggregate_four_week_heat(datetime(2026, 9, 17, 12, tzinfo=UTC))
    }
    assert midweek["term-a"] == 10
    before_anchor = {
        item.term_id: item.occurrence_count
        for item in repository.aggregate_four_week_heat(
            datetime(2026, 9, 13, 23, 59, 59, tzinfo=UTC)
        )
    }
    assert before_anchor["term-a"] == 106

    cross_year = {
        item.term_id: item.occurrence_count
        for item in repository.aggregate_four_week_heat(datetime(2026, 1, 5, tzinfo=UTC))
    }
    assert cross_year["term-c"] == 10
    assert datetime(2025, 12, 29, tzinfo=UTC).isocalendar()[:2] == (2026, 1)

    with pytest.raises(DomainError) as missing:
        repository.aggregate_four_week_heat(datetime(2027, 1, 4, tzinfo=UTC))
    assert missing.value.code == "published_statistics_not_found"
    with pytest.raises(DomainError) as non_utc:
        repository.aggregate_four_week_heat(datetime(2026, 9, 14))
    assert non_utc.value.code == "datetime_must_be_utc"
