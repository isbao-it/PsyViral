"""M-07候选批准、拒绝与冲突整体回滚的真实SQLite验收。"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import (
    ApprovedAlias,
    CandidateApproval,
    CandidateRejection,
    DomainError,
    PsychTerm,
)
from app.repositories import LexiconReviewRepository
from tests.integration.db.test_lexicon_stats_helpers import (
    CANDIDATE1,
    CLUSTER1,
    CLUSTER2,
    STATS1,
    U1,
    LexiconRows,
    candidate,
    cluster,
    statistics_set,
    term,
    uid,
    weekly_run,
)


def _seed_review_candidate(engine: Engine, *, status: str = "PENDING") -> LexiconRows:
    """写入审核所需用户、周任务、词簇、发布统计和候选。"""
    rows = LexiconRows(engine)
    rows.seed_base()
    rows.insert("weekly_lexicon_runs", weekly_run())
    rows.insert("term_clusters", cluster())
    rows.insert(
        "term_cluster_members",
        {
            "cluster_id": CLUSTER1,
            "surface_form": "好奇心",
            "normalized_form": "好奇心",
            "merge_method": "explicit",
            "merge_confidence": 1.0,
            "evidence_json": "{}",
        },
    )
    rows.insert(
        "term_cluster_members",
        {
            "cluster_id": CLUSTER1,
            "surface_form": "自动成员",
            "normalized_form": "自动成员",
            "merge_method": "suggested",
            "merge_confidence": 0.7,
            "evidence_json": "{}",
        },
    )
    rows.insert("statistics_sets", statistics_set())
    rows.insert("lexicon_candidates", candidate(status=status))
    return rows


def _approval(candidate_id: str = CANDIDATE1, statistics_set_id: str = STATS1) -> CandidateApproval:
    """构造只显式批准两个规范alias的审核命令。"""
    return CandidateApproval(
        candidate_id=candidate_id,
        reviewer_id=U1,
        canonical_name="好奇",
        expected_statistics_set_id=statistics_set_id,
        normalized_name="好奇",
        definition="由信息缺口触发的探索倾向",
        reason="证据充分",
        aliases=(
            ApprovedAlias(alias="好奇心", normalized_alias="好奇心"),
            ApprovedAlias(alias="求知欲", normalized_alias="求知欲"),
            ApprovedAlias(alias="求知慾", normalized_alias="求知欲"),
        ),
    )


def test_candidate_approval_commits_term_alias_candidate_and_review(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """批准在一个事务提交真实词、显式alias、候选、词簇和审核。"""
    _seed_review_candidate(repository_db)
    repository = LexiconReviewRepository(repository_factory, fixed_clock)
    result = repository.approve_candidate(_approval())

    assert isinstance(result, PsychTerm)
    assert result.canonical_name == "好奇"
    assert result.normalized_name == "好奇"
    assert result.definition == "由信息缺口触发的探索倾向"
    assert result.status.value == "ACTIVE"
    assert result.source == "REVIEW"
    assert result.cluster_id == CLUSTER1
    assert result.approved_by == U1
    assert result.approved_at == fixed_clock.now()
    assert repository_rows.rows(
        "SELECT alias,normalized_alias,term_id FROM psych_synonyms ORDER BY normalized_alias"
    ) == [("好奇心", "好奇心", result.id), ("求知欲", "求知欲", result.id)]
    assert (
        repository_rows.scalar(
            "SELECT count(*) FROM psych_synonyms WHERE normalized_alias='自动成员'"
        )
        == 0
    )
    assert repository_rows.rows(
        "SELECT status,statistics_set_id FROM lexicon_candidates WHERE id=:candidate",
        candidate=CANDIDATE1,
    ) == [("APPROVED", STATS1)]
    assert (
        repository_rows.scalar(
            "SELECT linked_term_id FROM term_clusters WHERE id=:cluster", cluster=CLUSTER1
        )
        == result.id
    )
    assert repository_rows.rows(
        "SELECT decision,reviewer,reason,reviewed_at,resulting_term_id,statistics_set_id "
        "FROM lexicon_reviews WHERE candidate_id=:candidate",
        candidate=CANDIDATE1,
    ) == [("APPROVED", U1, "证据充分", fixed_clock.now().isoformat(), result.id, STATS1)]

    before = {
        table: repository_rows.count(table)
        for table in ("psych_terms", "psych_synonyms", "lexicon_reviews")
    }
    with pytest.raises(DomainError, match="candidate_not_reviewable"):
        repository.approve_candidate(_approval(statistics_set_id=uid(999)))
    assert {
        table: repository_rows.count(table)
        for table in ("psych_terms", "psych_synonyms", "lexicon_reviews")
    } == before


def test_candidate_rejection_observing_and_conflict_rollback(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """拒绝可终决，OBSERVING、统计错配和名称冲突均零副作用。"""
    rows = _seed_review_candidate(repository_db)
    rows.insert(
        "term_clusters",
        cluster(id=CLUSTER2, representative_name="稀缺", normalized_key="稀缺"),
    )
    observing = uid(141)
    conflict = uid(142)
    rows.insert(
        "lexicon_candidates",
        candidate(id=observing, cluster_id=CLUSTER2, status="OBSERVING"),
    )
    run2 = uid(71)
    stats2 = uid(131)
    rows.insert("weekly_lexicon_runs", weekly_run(id=run2, pipeline_version="v2"))
    rows.insert(
        "statistics_sets",
        statistics_set(id=stats2, run_id=run2, stats_revision=2, manifest_hash="manifest-2"),
    )
    rows.insert(
        "lexicon_candidates",
        candidate(id=conflict, run_id=run2, cluster_id=CLUSTER2, statistics_set_id=stats2),
    )
    existing_term = uid(190)
    rows.insert(
        "psych_terms",
        term(
            id=existing_term,
            canonical_name="已存在",
            normalized_name="已存在",
            cluster_id=None,
        ),
    )
    rows.insert(
        "psych_synonyms",
        {
            "id": uid(191),
            "term_id": existing_term,
            "alias": "冲突",
            "normalized_alias": "冲突",
        },
    )
    repository = LexiconReviewRepository(repository_factory, fixed_clock)
    rejected = repository.reject_candidate(
        CandidateRejection(
            candidate_id=CANDIDATE1,
            reviewer_id=U1,
            reason="证据不足",
            expected_statistics_set_id=STATS1,
        )
    )
    assert rejected.status.value == "REJECTED"
    assert repository_rows.rows(
        "SELECT decision,reason,resulting_term_id,statistics_set_id FROM lexicon_reviews "
        "WHERE candidate_id=:candidate",
        candidate=CANDIDATE1,
    ) == [("REJECTED", "证据不足", None, STATS1)]

    before = {
        table: repository_rows.count(table)
        for table in ("psych_terms", "psych_synonyms", "lexicon_reviews")
    }
    for command in (
        CandidateRejection(
            candidate_id=observing,
            reviewer_id=U1,
            reason="不能审核观察项",
            expected_statistics_set_id=STATS1,
        ),
        CandidateRejection(
            candidate_id=conflict,
            reviewer_id=U1,
            reason="统计错配",
            expected_statistics_set_id=STATS1,
        ),
    ):
        with pytest.raises(DomainError, match="candidate_not_reviewable"):
            repository.reject_candidate(command)
    conflict_approval = _approval(conflict, stats2).model_copy(
        update={
            "canonical_name": "新词",
            "normalized_name": "新词",
            "aliases": (ApprovedAlias(alias="冲突", normalized_alias="冲突"),),
        }
    )
    with pytest.raises(DomainError, match="duplicate_review"):
        repository.approve_candidate(conflict_approval)
    assert {
        table: repository_rows.count(table)
        for table in ("psych_terms", "psych_synonyms", "lexicon_reviews")
    } == before
    assert repository_rows.rows(
        "SELECT status FROM lexicon_candidates WHERE id=:candidate", candidate=conflict
    ) == [("PENDING",)]
    assert repository_rows.rows(
        "SELECT linked_term_id FROM term_clusters WHERE id=:cluster", cluster=CLUSTER2
    ) == [(None,)]


@pytest.mark.parametrize("term_path", ["new", "existing_active"])
def test_gwt_10_02_approval_creates_or_links_term_atomically(
    term_path: str,
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """新词或既有ACTIVE词均一次提交，去重alias且不覆盖旧词审计。"""
    rows = _seed_review_candidate(repository_db)
    existing_id = uid(180)
    if term_path == "existing_active":
        rows.insert(
            "psych_terms",
            term(
                id=existing_id,
                canonical_name="旧主词",
                normalized_name="好奇",
                definition="原定义",
                cluster_id=None,
            ),
        )
        rows.insert(
            "psych_synonyms",
            {
                "id": uid(181),
                "term_id": existing_id,
                "alias": "既有好奇心",
                "normalized_alias": "好奇心",
            },
        )
        original = repository_rows.rows(
            "SELECT canonical_name,definition,approved_by,approved_at,cluster_id "
            "FROM psych_terms WHERE id=:term",
            term=existing_id,
        )
    command = _approval().model_copy(
        update={
            "aliases": (
                ApprovedAlias(alias="最后", normalized_alias="z-last"),
                ApprovedAlias(alias="首次展示", normalized_alias="a-first"),
                ApprovedAlias(alias="不得覆盖首次", normalized_alias="a-first"),
                ApprovedAlias(alias="好奇心", normalized_alias="好奇心"),
            )
        }
    )
    result = LexiconReviewRepository(repository_factory, fixed_clock).approve_candidate(command)

    if term_path == "existing_active":
        assert result.id == existing_id
        assert repository_rows.rows(
            "SELECT canonical_name,definition,approved_by,approved_at,cluster_id "
            "FROM psych_terms WHERE id=:term",
            term=existing_id,
        ) == original
    else:
        assert result.canonical_name == "好奇"
        assert result.source == "REVIEW"
    aliases = repository_rows.rows(
        "SELECT alias,normalized_alias FROM psych_synonyms WHERE term_id=:term ORDER BY rowid",
        term=result.id,
    )
    if term_path == "existing_active":
        assert aliases == [
            ("既有好奇心", "好奇心"),
            ("首次展示", "a-first"),
            ("最后", "z-last"),
        ]
    else:
        assert aliases == [
            ("首次展示", "a-first"),
            ("最后", "z-last"),
            ("好奇心", "好奇心"),
        ]
    assert repository_rows.scalar("SELECT count(*) FROM lexicon_reviews") == 1
    assert repository_rows.rows(
        "SELECT status FROM lexicon_candidates WHERE id=:candidate", candidate=CANDIDATE1
    ) == [("APPROVED",)]
    assert repository_rows.rows(
        "SELECT linked_term_id FROM term_clusters WHERE id=:cluster", cluster=CLUSTER1
    ) == [(result.id,)]


@pytest.mark.parametrize("conflict_kind", ["term_name", "alias"])
def test_gwt_10_03_named_unique_conflicts_roll_back_everything(
    conflict_kind: str,
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """主词或alias唯一冲突均返回duplicate_review且不留下部分写入。"""
    rows = _seed_review_candidate(repository_db)
    conflict_term = term(
        id=uid(190),
        canonical_name="占用词",
        normalized_name=("好奇" if conflict_kind == "term_name" else "其他"),
        cluster_id=None,
    )
    if conflict_kind == "term_name":
        conflict_term["status"] = "MERGED"
    rows.insert("psych_terms", conflict_term)
    if conflict_kind == "alias":
        rows.insert(
            "psych_synonyms",
            {
                "id": uid(191),
                "term_id": uid(190),
                "alias": "占用alias",
                "normalized_alias": "好奇心",
            },
        )
    tables = (
        "psych_terms",
        "psych_synonyms",
        "term_clusters",
        "lexicon_candidates",
        "lexicon_reviews",
    )
    before = {
        table: repository_rows.rows(f"SELECT * FROM {table} ORDER BY 1")
        for table in tables
    }

    with pytest.raises(DomainError, match="duplicate_review"):
        LexiconReviewRepository(repository_factory, fixed_clock).approve_candidate(_approval())

    assert {
        table: repository_rows.rows(f"SELECT * FROM {table} ORDER BY 1")
        for table in tables
    } == before


def test_gwt_10_04_rejection_preserves_all_history_tables(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """拒绝只新增终决并改候选，不删除或改写词簇及统计历史。"""
    _seed_review_candidate(repository_db)
    protected = (
        "term_cluster_members",
        "raw_term_extractions",
        "contribution_sets",
        "frequency_contributions",
        "term_frequency_snapshots",
        "statistics_sets",
    )
    before = {
        table: repository_rows.rows(f"SELECT * FROM {table} ORDER BY 1")
        for table in protected
    }
    result = LexiconReviewRepository(repository_factory, fixed_clock).reject_candidate(
        CandidateRejection(
            candidate_id=CANDIDATE1,
            reviewer_id=U1,
            reason="证据不足，保留历史",
            expected_statistics_set_id=STATS1,
        )
    )

    assert result.status.value == "REJECTED"
    assert repository_rows.rows(
        "SELECT decision,reviewer,reason,resulting_term_id,statistics_set_id "
        "FROM lexicon_reviews WHERE candidate_id=:candidate",
        candidate=CANDIDATE1,
    ) == [("REJECTED", U1, "证据不足，保留历史", None, STATS1)]
    assert {
        table: repository_rows.rows(f"SELECT * FROM {table} ORDER BY 1")
        for table in protected
    } == before


@pytest.mark.parametrize(
    ("scenario", "reviewable"),
    [
        ("missing", False),
        ("observing", False),
        ("approved", False),
        ("rejected", False),
        ("statistics_mismatch", False),
        ("direct_successor", False),
        ("self_points_to_old", True),
    ],
)
def test_gwt_10_05_only_pending_leaf_with_exact_statistics_is_reviewable(
    scenario: str,
    reviewable: bool,
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """精确统计集的PENDING叶子可终决，缺失、终态、观察和旧节点均零写。"""
    rows = _seed_review_candidate(repository_db)
    candidate_id = CANDIDATE1
    expected_statistics_set_id = STATS1
    if scenario == "missing":
        candidate_id = uid(999)
    elif scenario in {"observing", "approved", "rejected"}:
        with repository_db.begin() as connection:
            connection.execute(
                text("UPDATE lexicon_candidates SET status=:status WHERE id=:candidate"),
                {"status": scenario.upper(), "candidate": CANDIDATE1},
            )
    elif scenario == "statistics_mismatch":
        expected_statistics_set_id = uid(998)
    elif scenario == "direct_successor":
        run2, stats2 = uid(72), uid(132)
        rows.insert("weekly_lexicon_runs", weekly_run(id=run2, pipeline_version="v2"))
        rows.insert(
            "statistics_sets",
            statistics_set(id=stats2, run_id=run2, stats_revision=2, manifest_hash="manifest-2"),
        )
        rows.insert("term_clusters", cluster(id=CLUSTER2, normalized_key="后继"))
        rows.insert(
            "lexicon_candidates",
            candidate(
                id=uid(143),
                run_id=run2,
                cluster_id=CLUSTER2,
                statistics_set_id=stats2,
                supersedes_candidate_id=CANDIDATE1,
            ),
        )
    elif scenario == "self_points_to_old":
        old_run, old_stats, old_candidate, old_cluster = uid(75), uid(135), uid(146), uid(105)
        rows.insert("weekly_lexicon_runs", weekly_run(id=old_run, pipeline_version="v5"))
        rows.insert(
            "statistics_sets",
            statistics_set(
                id=old_stats,
                run_id=old_run,
                stats_revision=5,
                manifest_hash="manifest-5",
            ),
        )
        rows.insert("term_clusters", cluster(id=old_cluster, normalized_key="旧候选"))
        rows.insert(
            "lexicon_candidates",
            candidate(
                id=old_candidate,
                run_id=old_run,
                cluster_id=old_cluster,
                statistics_set_id=old_stats,
                status="REJECTED",
            ),
        )
        with repository_db.begin() as connection:
            connection.execute(
                text(
                    "UPDATE lexicon_candidates SET supersedes_candidate_id=:old "
                    "WHERE id=:candidate"
                ),
                {"old": old_candidate, "candidate": CANDIDATE1},
            )
    repository = LexiconReviewRepository(repository_factory, fixed_clock)
    command = CandidateRejection(
        candidate_id=candidate_id,
        reviewer_id=U1,
        reason="终决",
        expected_statistics_set_id=expected_statistics_set_id,
    )
    if reviewable:
        assert repository.reject_candidate(command).status.value == "REJECTED"
        assert repository_rows.scalar("SELECT count(*) FROM lexicon_reviews") == 1
    else:
        before = repository_rows.rows("SELECT * FROM lexicon_candidates ORDER BY 1")
        with pytest.raises(DomainError, match="candidate_not_reviewable"):
            repository.reject_candidate(command)
        assert repository_rows.rows("SELECT * FROM lexicon_candidates ORDER BY 1") == before
        assert repository_rows.scalar("SELECT count(*) FROM lexicon_reviews") == 0


def test_gwt_10_06_replay_concurrency_and_lock_timeout_have_distinct_results(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
    repository_rows: Any,
    fixed_clock: Any,
) -> None:
    """同决策返回原结果，异决策不可改历史，无终决写锁超时才lease_conflict。"""
    _seed_review_candidate(repository_db)
    repository = LexiconReviewRepository(repository_factory, fixed_clock)
    first = repository.approve_candidate(_approval())
    replay = repository.approve_candidate(
        _approval().model_copy(update={"reason": "不得覆盖", "canonical_name": "不得覆盖"})
    )
    assert replay.id == first.id
    assert repository_rows.scalar("SELECT count(*) FROM lexicon_reviews") == 1
    assert repository_rows.rows(
        "SELECT reviewer,reason,resulting_term_id FROM lexicon_reviews "
        "WHERE candidate_id=:candidate",
        candidate=CANDIDATE1,
    ) == [(U1, "证据充分", first.id)]
    with pytest.raises(DomainError, match="immutable_history"):
        repository.reject_candidate(
            CandidateRejection(
                candidate_id=CANDIDATE1,
                reviewer_id=U1,
                reason="不得改拒绝",
                expected_statistics_set_id=STATS1,
            )
        )

    run2, stats2, candidate2 = uid(73), uid(133), uid(144)
    rows = LexiconRows(repository_db)
    rows.insert("weekly_lexicon_runs", weekly_run(id=run2, pipeline_version="v3"))
    rows.insert(
        "statistics_sets",
        statistics_set(id=stats2, run_id=run2, stats_revision=3, manifest_hash="manifest-3"),
    )
    rows.insert("term_clusters", cluster(id=CLUSTER2, normalized_key="并发"))
    rows.insert(
        "lexicon_candidates",
        candidate(id=candidate2, run_id=run2, cluster_id=CLUSTER2, statistics_set_id=stats2),
    )
    concurrent_command = _approval(candidate2, stats2).model_copy(
        update={"normalized_name": "并发词", "canonical_name": "并发词", "aliases": ()}
    )
    barrier = Barrier(2)

    def concurrent_approve() -> tuple[str, str]:
        barrier.wait()
        try:
            return ("ok", repository.approve_candidate(concurrent_command).id)
        except DomainError as error:
            return ("error", error.code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(concurrent_approve) for _ in range(2)]
        outcomes = [future.result() for future in futures]
    assert [kind for kind, _ in outcomes] == ["ok", "ok"]
    assert len({value for _, value in outcomes}) == 1
    assert repository_rows.scalar(
        "SELECT count(*) FROM lexicon_reviews WHERE candidate_id=:candidate", candidate=candidate2
    ) == 1

    run3, stats3, candidate3, cluster3 = uid(74), uid(134), uid(145), uid(104)
    rows.insert("weekly_lexicon_runs", weekly_run(id=run3, pipeline_version="v4"))
    rows.insert(
        "statistics_sets",
        statistics_set(id=stats3, run_id=run3, stats_revision=4, manifest_hash="manifest-4"),
    )
    rows.insert("term_clusters", cluster(id=cluster3, normalized_key="锁等待"))
    rows.insert(
        "lexicon_candidates",
        candidate(id=candidate3, run_id=run3, cluster_id=cluster3, statistics_set_id=stats3),
    )
    locked_command = CandidateRejection(
        candidate_id=candidate3,
        reviewer_id=U1,
        reason="锁定时不可写",
        expected_statistics_set_id=stats3,
    )
    lock = repository_db.connect()
    # 引擎会自动开启延迟事务；首次哑写取得SQLite单写者资格并保持到回滚。
    lock.exec_driver_sql(
        "UPDATE lexicon_candidates SET status = status WHERE id = ?",
        (candidate3,),
    )
    try:
        with pytest.raises(DomainError, match="lease_conflict"):
            repository.reject_candidate(locked_command)
    finally:
        lock.rollback()
        lock.close()

    final_rejection = repository.reject_candidate(locked_command)
    assert repository.reject_candidate(
        locked_command.model_copy(update={"reason": "不得覆盖原理由"})
    ).id == final_rejection.id
    with pytest.raises(DomainError, match="immutable_history"):
        repository.approve_candidate(_approval(candidate3, stats3))
    with pytest.raises(DomainError, match="candidate_not_reviewable"):
        repository.reject_candidate(
            locked_command.model_copy(update={"expected_statistics_set_id": uid(999)})
        )

    review_unique = IntegrityError(
        None,
        None,
        sqlite3.IntegrityError(
            "UNIQUE constraint failed: lexicon_reviews.candidate_id"
        ),
    )
    term_unique = IntegrityError(
        None,
        None,
        sqlite3.IntegrityError(
            "UNIQUE constraint failed: psych_terms.normalized_name"
        ),
    )
    other_integrity = IntegrityError(
        None,
        None,
        sqlite3.IntegrityError("FOREIGN KEY constraint failed"),
    )
    locked_error = OperationalError(
        None, None, sqlite3.OperationalError("database is locked")
    )
    other_operational = OperationalError(
        None, None, sqlite3.OperationalError("disk I/O error")
    )

    assert repository._approval_after_integrity(_approval(), review_unique).id == first.id
    with pytest.raises(DomainError, match="duplicate_review"):
        repository._approval_after_integrity(_approval(), term_unique)
    with pytest.raises(DomainError, match="candidate_not_reviewable"):
        repository._approval_after_integrity(_approval(), other_integrity)
    assert (
        repository._rejection_after_integrity(locked_command, review_unique).id
        == final_rejection.id
    )
    with pytest.raises(DomainError, match="candidate_not_reviewable"):
        repository._rejection_after_integrity(locked_command, other_integrity)
    assert repository._approval_after_lock(_approval(), locked_error).id == first.id
    with pytest.raises(DomainError, match="candidate_not_reviewable"):
        repository._approval_after_lock(_approval(), other_operational)
    assert (
        repository._rejection_after_lock(locked_command, locked_error).id
        == final_rejection.id
    )
    with pytest.raises(DomainError, match="candidate_not_reviewable"):
        repository._rejection_after_lock(locked_command, other_operational)
