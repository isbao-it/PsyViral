"""M-03完整贡献、统计发布与候选批次的真实SQLite验收。"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.domain.entities import (
    AppendContributionSetCommand,
    ContributionItem,
    ContributionSet,
    DomainError,
    LexiconCandidate,
    LexiconCandidateCreate,
    PublishStatisticsSetCommand,
    StatisticsSet,
    StatisticsSetCaseInput,
    StatisticsSnapshotInput,
)
from app.repositories import WeeklyLexiconRepository
from tests.integration.db.test_lexicon_stats_helpers import (
    A1,
    CLUSTER1,
    CLUSTER2,
    CONTRIB1,
    INPUT1,
    RUN1,
    STATS1,
    V1,
    LexiconRows,
    cluster,
    contribution,
    contribution_set,
    statistics_set,
    uid,
    weekly_input,
    weekly_run,
)

WINDOW_START = datetime(2026, 8, 17, tzinfo=UTC)
WINDOW_END = datetime(2026, 9, 14, tzinfo=UTC)
WEEKS = tuple(WINDOW_START + timedelta(days=7 * index) for index in range(4))


def _seed_weekly_parents(engine: Engine) -> LexiconRows:
    """写入周批命令所需的案例、运行、输入和两个词簇。"""
    rows = LexiconRows(engine)
    rows.seed_base()
    rows.insert("weekly_lexicon_runs", weekly_run())
    rows.insert("weekly_run_inputs", weekly_input())
    rows.insert("term_clusters", cluster())
    rows.insert(
        "term_clusters",
        cluster(id=CLUSTER2, representative_name="稀缺", normalized_key="稀缺"),
    )
    return rows


def _snapshot(
    identifier: str, cluster_id: str, week_start: datetime, value: int = 1
) -> StatisticsSnapshotInput:
    """构造一个带显式修订和UTC时间的发布快照输入。"""
    return StatisticsSnapshotInput(
        id=identifier,
        cluster_id=cluster_id,
        week_start=week_start,
        occurrence_count=value,
        document_count=1 if value else 0,
        representative_name="好奇",
        computed_at=datetime(2026, 9, 14, tzinfo=UTC),
        stats_revision=1,
        eligibility_revision=1,
    )


def _manifest(
    cases: tuple[StatisticsSetCaseInput, ...], snapshots: tuple[StatisticsSnapshotInput, ...]
) -> str:
    """按B2字段白名单和稳定排序独立计算测试期望manifest。"""
    payload = {
        "cases": [
            {
                "case_id": item.case_id,
                "week_start": item.week_start.isoformat().replace("+00:00", "Z"),
                "contribution_set_id": item.contribution_set_id,
                "eligible": item.eligible,
                "exclusion_reason": item.exclusion_reason,
            }
            for item in sorted(cases, key=lambda item: (item.case_id, item.week_start))
        ],
        "snapshots": [
            {
                "cluster_id": item.cluster_id,
                "week_start": item.week_start.isoformat().replace("+00:00", "Z"),
                "snapshot_id": item.id,
            }
            for item in sorted(
                snapshots, key=lambda item: (item.cluster_id, item.week_start, item.id)
            )
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _publish_command(
    *,
    identifier: str = STATS1,
    stats_revision: int = 1,
    snapshots: tuple[StatisticsSnapshotInput, ...] | None = None,
    manifest_hash: str | None = None,
    rules_json: str = "{}",
) -> PublishStatisticsSetCommand:
    """构造含一个案例选择和一个词簇四桶的完整发布命令。"""
    actual_snapshots = snapshots or tuple(
        _snapshot(uid(300 + index), CLUSTER1, week, value=index) for index, week in enumerate(WEEKS)
    )
    if stats_revision != 1:
        actual_snapshots = tuple(
            item.model_copy(update={"stats_revision": stats_revision}) for item in actual_snapshots
        )
    cases = (
        StatisticsSetCaseInput(
            case_id=V1,
            week_start=WEEKS[-1],
            contribution_set_id=CONTRIB1,
            eligible=True,
            exclusion_reason=None,
        ),
    )
    return PublishStatisticsSetCommand(
        id=identifier,
        run_id=RUN1,
        window_start=WINDOW_START,
        window_end=WINDOW_END,
        stats_revision=stats_revision,
        eligibility_revision=1,
        rules_json=rules_json,
        manifest_hash=manifest_hash
        if manifest_hash is not None
        else _manifest(cases, actual_snapshots),
        cases=cases,
        snapshots=actual_snapshots,
    )


def test_contribution_set_is_append_only_and_history_is_read_only(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
) -> None:
    """完整新贡献可追加，非法成员和旧ID覆盖均整事务回滚。"""
    rows = _seed_weekly_parents(repository_db)
    rows.insert("contribution_sets", contribution_set())
    rows.insert("frequency_contributions", contribution())
    repository = WeeklyLexiconRepository(repository_factory)
    second_id = uid(210)
    command = AppendContributionSetCommand(
        id=second_id,
        case_id=V1,
        week_start=WEEKS[-1],
        revision_no=2,
        input_item_id=INPUT1,
        source_analysis_id=A1,
        normalization_json='{"version":2}',
        supersedes_set_id=CONTRIB1,
        contributions=(
            ContributionItem(
                id=uid(212), cluster_id=CLUSTER2, occurrence_count=0, document_present=0
            ),
            ContributionItem(
                id=uid(211), cluster_id=CLUSTER1, occurrence_count=1, document_present=1
            ),
        ),
    )

    result = repository.append_contribution_set(command)
    assert isinstance(result, ContributionSet)
    assert result.id == second_id
    assert result.status.value == "READY"
    assert [item.cluster_id for item in result.contributions] == [CLUSTER1, CLUSTER2]
    assert [(item.occurrence_count, item.document_present) for item in result.contributions] == [
        (1, 1),
        (0, 0),
    ]
    assert rows.rows(
        "frequency_contributions",
        "contribution_set_id,case_id,week_start,source_analysis_id,occurrence_count",
    )[-2:] == [
        (second_id, V1, WEEKS[-1].isoformat(), A1, 1),
        (second_id, V1, WEEKS[-1].isoformat(), A1, 0),
    ]
    assert rows.count("contribution_sets") == 2

    duplicate = command.model_copy(
        update={
            "id": uid(213),
            "revision_no": 3,
            "supersedes_set_id": second_id,
            "contributions": (command.contributions[0], command.contributions[0]),
        }
    )
    before = (rows.count("contribution_sets"), rows.count("frequency_contributions"))
    with pytest.raises(DomainError):
        repository.append_contribution_set(duplicate)
    for invalid_item in (
        ContributionItem(id=uid(214), cluster_id=CLUSTER1, occurrence_count=-1, document_present=1),
        ContributionItem(id=uid(215), cluster_id=CLUSTER1, occurrence_count=1, document_present=2),
    ):
        with pytest.raises(DomainError):
            repository.append_contribution_set(
                duplicate.model_copy(
                    update={"id": invalid_item.id, "contributions": (invalid_item,)}
                )
            )
    with pytest.raises(DomainError, match="immutable_history"):
        repository.append_contribution_set(
            command.model_copy(update={"normalization_json": "changed"})
        )
    assert (rows.count("contribution_sets"), rows.count("frequency_contributions")) == before
    assert rows.rows(
        "frequency_contributions",
        "occurrence_count",
    )[0] == (2,)


def test_statistics_publish_is_atomic_complete_and_immutable(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
) -> None:
    """同一发布竞争幂等，四桶、manifest和PUBLISHED历史不可改写。"""
    rows = _seed_weekly_parents(repository_db)
    rows.insert("contribution_sets", contribution_set())
    rows.insert("frequency_contributions", contribution())
    command = _publish_command()
    barrier = threading.Barrier(2)
    results: list[StatisticsSet] = []
    errors: list[BaseException] = []

    def publish() -> None:
        """使用独立仓储调用参与同ID发布竞争。"""
        try:
            barrier.wait(timeout=30)
            results.append(
                WeeklyLexiconRepository(repository_factory).publish_statistics_set(command)
            )
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=publish) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == [], [
        (type(error).__name__, str(error), repr(error.__cause__)) for error in errors
    ]
    assert [item.id for item in results] == [STATS1, STATS1]
    assert all(item.status.value == "PUBLISHED" for item in results)
    assert rows.count("statistics_sets") == 1
    assert rows.count("statistics_set_snapshots") == 4
    assert [item.week_start for item in results[0].snapshots] == list(WEEKS)
    assert results[0].manifest_hash == _manifest(command.cases, command.snapshots)

    repository = WeeklyLexiconRepository(repository_factory)
    assert repository.publish_statistics_set(command) == results[0]
    with pytest.raises(DomainError, match="statistics_publish_conflict"):
        repository.publish_statistics_set(
            command.model_copy(update={"rules_json": '{"changed":true}'})
        )
    before = (
        rows.count("statistics_sets"),
        rows.count("term_frequency_snapshots"),
        rows.count("statistics_set_snapshots"),
    )
    missing_bucket = command.snapshots[:-1]
    with pytest.raises(DomainError):
        repository.publish_statistics_set(
            _publish_command(
                identifier=uid(320),
                stats_revision=2,
                snapshots=missing_bucket,
                manifest_hash=_manifest(command.cases, missing_bucket),
            )
        )
    with pytest.raises(DomainError):
        repository.publish_statistics_set(
            _publish_command(identifier=uid(321), stats_revision=2, manifest_hash="")
        )
    assert (
        rows.count("statistics_sets"),
        rows.count("term_frequency_snapshots"),
        rows.count("statistics_set_snapshots"),
    ) == before


def test_candidate_batch_requires_published_statistics_and_is_atomic(
    repository_db: Engine,
    repository_factory: sessionmaker[Session],
) -> None:
    """候选只绑定manifest非空的PUBLISHED集合，任一非法项使整批回滚。"""
    rows = _seed_weekly_parents(repository_db)
    cluster3 = uid(82)
    rows.insert(
        "term_clusters", cluster(id=cluster3, representative_name="共鸣", normalized_key="共鸣")
    )
    rows.insert("statistics_sets", statistics_set())
    building_id = uid(131)
    empty_id = uid(132)
    rows.insert(
        "statistics_sets",
        statistics_set(
            id=building_id,
            stats_revision=2,
            status="BUILDING",
            manifest_hash="building",
        ),
    )
    rows.insert(
        "statistics_sets",
        statistics_set(id=empty_id, stats_revision=3, manifest_hash=" "),
    )
    repository = WeeklyLexiconRepository(repository_factory)
    commands = tuple(
        LexiconCandidateCreate(
            id=uid(400 + index),
            run_id=RUN1,
            cluster_id=cluster_id,
            proposed_name=name,
            four_week_occurrences=10 + index,
            four_week_documents=5 + index,
            active_weeks=4,
            stability_score=0.8 + index / 100,
            statistics_set_id=STATS1,
            status="PENDING",
        )
        for index, (cluster_id, name) in enumerate(
            ((CLUSTER2, "稀缺"), (cluster3, "共鸣"), (CLUSTER1, "好奇"))
        )
    )

    result = repository.create_candidates(commands)
    assert all(isinstance(item, LexiconCandidate) for item in result)
    assert [item.id for item in result] == [item.id for item in commands]
    for item, command_item in zip(result, commands, strict=True):
        assert item.model_dump(exclude={"status", "created_at"}) == command_item.model_dump(
            exclude={"status"}
        )
        assert item.status == command_item.status
        assert item.status.value == "PENDING"
        assert item.created_at.tzinfo is not None

    before = rows.count("lexicon_candidates")
    invalid_valid = commands[0].model_copy(update={"id": uid(410), "run_id": uid(71)})
    rows.insert("weekly_lexicon_runs", weekly_run(id=uid(71), pipeline_version="other"))
    for invalid_stats in (building_id, empty_id):
        invalid = commands[1].model_copy(
            update={
                "id": uid(411) if invalid_stats == building_id else uid(412),
                "statistics_set_id": invalid_stats,
            }
        )
        with pytest.raises(DomainError, match="candidate_not_reviewable"):
            repository.create_candidates((invalid_valid, invalid))
        assert rows.count("lexicon_candidates") == before
    assert rows.rows("lexicon_candidates", "id,status,statistics_set_id") == [
        (item.id, "PENDING", STATS1) for item in commands
    ]
