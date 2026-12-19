"""卡09周词库更新流水线的七组行为验收。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.agents.lexicon import WeeklyLexiconAgent
from app.core.config import LexiconWeeklyConfig
from app.domain.entities import (
    AppendContributionSetCommand,
    ContributionItem,
    ContributionSetStatus,
    DomainError,
    JobState,
    LexiconCandidateStatus,
    LLMAttempt,
    LLMGeneration,
    WeeklyExtractionItem,
    WeeklyExtractionResponse,
    WeeklyInputItem,
    WeeklyInputManifest,
    WeeklyLexiconCommand,
    WeeklyLexiconRunRecord,
)
from app.repositories.weekly_lexicon import WeeklyLexiconRepository

NOW = datetime(2026, 9, 14, tzinfo=UTC)
WEEK_START = datetime(2026, 9, 7, tzinfo=UTC)
WEEK_END = datetime(2026, 9, 14, tzinfo=UTC)


class FakeClock:
    """返回测试固定UTC时刻。"""

    def now(self) -> datetime:
        """返回固定时刻。"""
        return NOW


class FakeLLM:
    """按案例ID返回确定性提取结果并记录调用次数。"""

    def __init__(self) -> None:
        """初始化调用记录。"""
        self.calls = 0

    def generate(self, messages: object, schema: type, task_type: str) -> object:
        """返回只含证据定位、不复制原文的结构化结果。"""
        self.calls += 1
        assert task_type == "WEEKLY_LEXICON_EXTRACT"
        assert schema is WeeklyExtractionResponse
        return WeeklyExtractionResponse(
            items=(
                WeeklyExtractionItem(
                    surface_form=" 情绪-价值 ",
                    count=2,
                    confidence=0.95,
                    evidence=(
                        {
                            "source_type": "TRANSCRIPT",
                            "source_id": "seg-1",
                            "field": "text",
                        },
                    ),
                ),
            )
        )

    def generate_metered(
        self, messages: object, schema: type, task_type: str, request_id: str
    ) -> LLMGeneration[WeeklyExtractionResponse]:
        """按卡17冻结的计量接缝返回同一结构化结果与一条本地attempt。

        为什么改（卡17 R01）：周词库Agent改走 `generate_metered`，批次要引用真实审计行；
        本夹具的零消耗本地attempt语义与开发桩一致，既有断言未变。
        """
        del request_id
        return LLMGeneration(
            output=self.generate(messages, schema, task_type),
            attempts=(
                LLMAttempt(
                    model_call_id="lexicon-fake-attempt-1",
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost=0.0,
                    provider_called=True,
                    zero_consumption_proven=True,
                    retryable=False,
                    retry_after_seconds=None,
                ),
            ),
        )


class FakeRepository:
    """以内存记录模拟冻结端口，便于验证Agent编排边界。"""

    def __init__(self) -> None:
        """初始化任务、manifest与写入计数。"""
        self.run = WeeklyLexiconRunRecord(
            job_id="job-09",
            run_id="run-09",
            state=JobState.RUNNING,
            input_manifest_hash=None,
            input_count=None,
            input_failed_count=0,
            statistics_set_id=None,
        )
        payload = json.dumps(
            {
                "case_id": "case-1",
                "sources": [
                    {
                        "source_type": "TRANSCRIPT",
                        "source_id": "seg-1",
                        "field": "text",
                        "value": "SENTINEL_RAW_TEXT",
                    }
                ],
            },
            ensure_ascii=False,
        )
        self.manifest = WeeklyInputManifest(
            run_id="run-09",
            input_manifest_hash="a" * 64,
            input_locked_at=NOW,
            items=(
                WeeklyInputItem(
                    id="input-1",
                    run_id="run-09",
                    case_id="case-1",
                    case_revision_id="revision-1",
                    analysis_id="analysis-1",
                    input_json=payload,
                    input_hash="b" * 64,
                    status="PENDING",
                    error=None,
                ),
            ),
        )
        self.extractions: list[object] = []
        self.normalizations: list[object] = []
        self.steps: list[object] = []
        self.candidates: list[object] = []

    def start_or_get_run(self, command: object, idempotency_key: str, rules_hash: str) -> object:
        """返回同一任务，模拟唯一幂等键赢家。"""
        assert idempotency_key == "weekly-lexicon:2026-09-07:lexicon-v1"
        assert len(rules_hash) == 64
        return self.run

    def lock_or_load_inputs(
        self, run_id: str, week_start: datetime, week_end: datetime, locked_at: datetime
    ) -> WeeklyInputManifest:
        """返回冻结且稳定的输入manifest。"""
        return self.manifest

    def save_extraction_batch(self, command: object) -> None:
        """记录提取批次。"""
        self.extractions.append(command)

    def save_normalization_batch(self, command: object) -> None:
        """记录归一化批次。"""
        self.normalizations.append(command)

    def record_weekly_step(self, result: object) -> object:
        """记录周批步骤。"""
        self.steps.append(result)
        return result

    def finish_run(
        self,
        run_id: str,
        state: JobState,
        error_code: str | None,
        statistics_set_id: str | None = None,
    ) -> WeeklyLexiconRunRecord:
        """返回终态任务记录。"""
        self.run = self.run.model_copy(
            update={
                "state": state,
                "input_manifest_hash": self.manifest.input_manifest_hash,
                "input_count": len(self.manifest.items),
                "statistics_set_id": statistics_set_id,
            }
        )
        return self.run

    def append_contribution_set(self, command: object) -> object:
        """Agent通过归一化批次统一保存贡献，不直接调用旧入口。"""
        raise AssertionError("unexpected legacy call")

    def publish_statistics_set(self, command: object) -> object:
        """返回最小PUBLISHED投影。"""
        from app.domain.entities import StatisticsSet, StatisticsSetStatus

        return StatisticsSet(
            **command.model_dump(),
            status=StatisticsSetStatus.PUBLISHED,
            created_at=NOW,
        )

    def create_candidates(self, commands: object) -> object:
        """记录候选命令并返回相同顺序。"""
        self.candidates.extend(commands)
        return ()


def _command(**changes: object) -> WeeklyLexiconCommand:
    """生成标准已闭窗周命令。"""
    values = {"week_start": WEEK_START, "week_end": WEEK_END}
    values.update(changes)
    return WeeklyLexiconCommand(**values)


def test_gwt_09_01_week_window_and_idempotency() -> None:
    """09-01：拒绝坏周窗，同键成功重放不再次调用LLM。"""
    from app.agents.lexicon import WeeklyLexiconAgent

    repository = FakeRepository()
    llm = FakeLLM()
    agent = WeeklyLexiconAgent(repository, llm, FakeClock(), LexiconWeeklyConfig())
    with pytest.raises(DomainError) as invalid_datetime:
        _command(week_start=WEEK_START.replace(tzinfo=None))
    assert invalid_datetime.value.code == "datetime_must_be_utc"
    for bad in (
        _command(week_start=WEEK_START + timedelta(days=1), week_end=WEEK_END + timedelta(days=1)),
        _command(week_end=WEEK_END - timedelta(microseconds=1)),
        _command(week_start=WEEK_END, week_end=WEEK_END + timedelta(days=7)),
    ):
        with pytest.raises(DomainError) as caught:
            agent.run(bad)
        assert caught.value.code in {"datetime_must_be_utc", "invalid_week_window"}

    first = agent.run(_command())
    assert first.job_id == "job-09"
    assert llm.calls == 1
    replay = agent.run(_command())
    assert replay.job_id == first.job_id
    assert llm.calls == 1


def test_gwt_09_02_input_manifest_is_stable_and_keeps_zero_or_failed_items() -> None:
    """09-02：manifest使用稳定排序规范JSON，空集合也有真实hash。"""
    from app.agents.lexicon import canonical_manifest_hash

    one = {"case_id": "b", "input_hash": "2"}
    two = {"case_id": "a", "input_hash": "1"}
    assert canonical_manifest_hash((one, two)) == canonical_manifest_hash((two, one))
    assert canonical_manifest_hash(()) == (
        "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"
    )
    failed = WeeklyInputItem(
        id="failed",
        run_id="run",
        case_id="case",
        case_revision_id="revision",
        analysis_id="analysis",
        input_json="{}",
        input_hash="f" * 64,
        status="FAILED",
        error="analysis_generation_failed",
    )
    assert failed.status == "FAILED"


def test_gwt_09_03_structured_extraction_rejects_bad_values_without_leaking_text() -> None:
    """09-03：提取DTO校验count、confidence和证据枚举。"""
    with pytest.raises(DomainError) as invalid_count:
        WeeklyExtractionItem(surface_form="x", count=0, confidence=0.5, evidence=())
    assert invalid_count.value.code == "invalid_analysis_payload"
    with pytest.raises(DomainError) as invalid_confidence:
        WeeklyExtractionItem(surface_form="x", count=1, confidence=1.1, evidence=())
    assert invalid_confidence.value.code == "invalid_analysis_payload"
    with pytest.raises(DomainError) as invalid_evidence:
        WeeklyExtractionItem(
            surface_form="x",
            count=1,
            confidence=0.5,
            evidence=({"source_type": "OTHER", "source_id": "1", "field": "x"},),
        )
    assert invalid_evidence.value.code == "invalid_analysis_payload"


@pytest.mark.parametrize(
    ("documents", "weeks", "eligible"),
    [(2, 1, False), (3, 1, True), (2, 2, True)],
)
def test_gwt_09_04_normalization_prefilter_and_complete_link(
    documents: int, weeks: int, eligible: bool
) -> None:
    """09-04：弱预筛为3 OR 2，规范化与complete-link保持确定。"""
    from app.agents.lexicon import (
        bigram_jaccard,
        complete_link_clusters,
        edit_ratio,
        normalize_surface_form,
        passes_merge_prefilter,
    )

    config = LexiconWeeklyConfig()
    assert passes_merge_prefilter(documents, weeks, config) is eligible
    assert normalize_surface_form(" Ａ- B。") == "ab"
    assert edit_ratio("情绪价值", "情绪价直") == Decimal("0.25")
    assert bigram_jaccard("情绪价值", "情绪价直") == Decimal("0.5")
    edges = {("a", "b"), ("b", "c")}
    assert complete_link_clusters(("c", "a", "b"), edges) == (("a", "b"), ("c",))


def test_gwt_09_05_four_buckets_representative_and_w4_exclusion() -> None:
    """09-05：四桶补零、文频去重、W-4出窗及代表词并列键稳定。"""
    from app.agents.lexicon import aggregate_four_week_cluster

    rows = (
        {"week_start": WEEK_START, "case_id": "c1", "surface_form": "B", "count": 2},
        {"week_start": WEEK_START, "case_id": "c1", "surface_form": "b", "count": 3},
        {
            "week_start": WEEK_START - timedelta(days=28),
            "case_id": "old",
            "surface_form": "a",
            "count": 99,
        },
    )
    result = aggregate_four_week_cluster(rows, WEEK_END)
    assert result["occurrences"] == 5
    assert result["documents"] == 1
    assert result["active_weeks"] == 1
    assert result["buckets"] == (0, 0, 0, 5)
    assert result["representative_name"] == "b"


def test_gwt_09_06_threshold_status_stability_and_nineteen_rules() -> None:
    """09-06：最终门槛、稳定分、候选状态与19项规则报告精确。"""
    from app.agents.lexicon import build_rules_report, candidate_status, stability_score

    config = LexiconWeeklyConfig()
    report = build_rules_report(config)
    assert len(report) == 19
    assert report["merge_prefilter_document_count_min"] == 3
    assert report["merge_prefilter_active_weeks_min"] == 2
    assert report["merge_prefilter_logic"] == "OR"
    assert report["merge_prefilter_scope"] == "surface_form_four_week"
    assert candidate_status(3, 8, 8, complete_weeks=True) is LexiconCandidateStatus.PENDING
    assert candidate_status(2, 99, 8, complete_weeks=True) is LexiconCandidateStatus.OBSERVING
    assert candidate_status(4, 99, 8, complete_weeks=False) is LexiconCandidateStatus.OBSERVING
    assert stability_score(3, 4, 8) == 0.375000


def test_gwt_09_07_contract_guards_and_candidate_write_boundary() -> None:
    """09-07：版本、枚举、错误码和候选写边界不发生漂移。"""
    from app.domain.entities import (
        ContributionSetStatus,
        JobState,
        LexiconCandidateCreate,
        LexiconCandidateStatus,
        StatisticsSetStatus,
        TermStatus,
    )
    from app.domain.ports import WeeklyLexiconRepositoryPort

    assert set(WeeklyLexiconRepositoryPort.__dict__) >= {
        "append_contribution_set",
        "publish_statistics_set",
        "create_candidates",
        "start_or_get_run",
        "lock_or_load_inputs",
        "save_extraction_batch",
        "save_normalization_batch",
        "record_weekly_step",
        "finish_run",
    }
    assert [item.value for item in TermStatus] == ["CANDIDATE", "ACTIVE", "REJECTED", "MERGED"]
    assert [item.value for item in LexiconCandidateStatus] == [
        "PENDING",
        "APPROVED",
        "REJECTED",
        "OBSERVING",
    ]
    assert [item.value for item in ContributionSetStatus] == ["BUILDING", "READY"]
    assert [item.value for item in StatisticsSetStatus] == ["BUILDING", "PUBLISHED"]
    assert [item.value for item in JobState] == ["RUNNING", "SUCCESS", "FAILED", "RESUMED"]
    with pytest.raises(DomainError) as invalid_candidate_status:
        LexiconCandidateCreate(
            id="candidate",
            run_id="run",
            cluster_id="cluster",
            proposed_name="term",
            four_week_occurrences=1,
            four_week_documents=1,
            active_weeks=1,
            stability_score=0.25,
            statistics_set_id="stats",
            supersedes_candidate_id=None,
            status=LexiconCandidateStatus.APPROVED,
        )
    assert invalid_candidate_status.value.code == "candidate_not_reviewable"

    # 真SQLite同时覆盖既有三方法与卡09新增短事务；SQLite测试连接默认不启用
    # 外键执行，避免为了本卡构造白名单外上游案例/分析fixture。
    from sqlalchemy import create_engine, func, insert, select
    from sqlalchemy.orm import sessionmaker

    from app.domain.entities import (
        AppendContributionSetCommand,
        ContributionItem,
        JobStepResult,
        PipelineStep,
        PublishStatisticsSetCommand,
        StatisticsSetCaseInput,
        StatisticsSnapshotInput,
        TermClusterMemberUpsert,
        TermClusterUpsert,
        WeeklyExtractionBatch,
        WeeklyExtractionEvidence,
        WeeklyExtractionItem,
        WeeklyNormalizationBatch,
    )
    from app.repositories import weekly_lexicon as storage

    engine = create_engine("sqlite:///:memory:")
    storage.ContributionSetRow.metadata.create_all(engine)
    repository = storage.WeeklyLexiconRepository(sessionmaker(bind=engine, expire_on_commit=False))

    contribution = AppendContributionSetCommand(
        id="contribution-1",
        case_id="case-1",
        week_start=WEEK_START,
        revision_no=1,
        input_item_id="input-1",
        source_analysis_id="analysis-1",
        normalization_json="{}",
        supersedes_set_id=None,
        contributions=(
            ContributionItem(
                id="frequency-1",
                cluster_id="cluster-1",
                occurrence_count=3,
                document_present=1,
            ),
        ),
    )
    assert repository.append_contribution_set(contribution).status is ContributionSetStatus.READY
    with pytest.raises(DomainError):
        repository.append_contribution_set(
            contribution.model_copy(
                update={"id": "bad", "week_start": WEEK_START + timedelta(days=1)}
            )
        )
    # R01b仅更正冻结了非幂等缺陷的旧断言；同载荷回放不能写库或增加频次。
    tables = (storage.ContributionSetRow.__table__, storage.FrequencyContributionRow.__table__)
    with engine.connect() as connection:
        before = {
            table.name: list(connection.execute(select(table).order_by(table.c.id)).mappings())
            for table in tables
        }
    writes: list[str] = []

    def observe_replay_write(
        connection: Any,
        cursor: object,
        statement: str,
        parameters: object,
        context: Any,
        executemany: bool,
    ) -> None:
        """监听此次回放的写SQL，避免仅凭行数漏掉原地更新。"""
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", observe_replay_write)
    try:
        replay = repository.append_contribution_set(contribution)
    finally:
        event.remove(engine, "before_cursor_execute", observe_replay_write)
    assert replay.status is ContributionSetStatus.READY
    assert replay.model_dump(exclude={"status", "created_at"}) == contribution.model_dump()
    assert replay.created_at == before["contribution_sets"][0]["created_at"]
    assert writes == []
    with engine.connect() as connection:
        for table in tables:
            after = list(connection.execute(select(table).order_by(table.c.id)).mappings())
            assert after == before[table.name]
            assert len(after) == len(before[table.name])
            assert {row["id"] for row in after} == {row["id"] for row in before[table.name]}

    snapshots = tuple(
        StatisticsSnapshotInput(
            id=f"snapshot-{offset}",
            cluster_id="cluster-1",
            week_start=WEEK_START - timedelta(days=21 - 7 * offset),
            occurrence_count=3 if offset == 3 else 0,
            document_count=1 if offset == 3 else 0,
            representative_name="情绪价值",
            computed_at=NOW,
            stats_revision=1,
            eligibility_revision=1,
        )
        for offset in range(4)
    )
    publish = PublishStatisticsSetCommand(
        id="statistics-1",
        run_id="run-1",
        window_start=WEEK_START - timedelta(days=21),
        window_end=WEEK_END,
        stats_revision=1,
        eligibility_revision=1,
        rules_json="{}",
        manifest_hash="0" * 64,
        cases=(
            StatisticsSetCaseInput(
                case_id="case-1",
                week_start=WEEK_START,
                contribution_set_id="contribution-1",
                eligible=True,
                exclusion_reason=None,
            ),
        ),
        snapshots=snapshots,
    )
    publish = publish.model_copy(update={"manifest_hash": storage._manifest(publish)})
    assert repository.publish_statistics_set(publish).status is StatisticsSetStatus.PUBLISHED
    assert repository.publish_statistics_set(publish).id == "statistics-1"
    with pytest.raises(DomainError):
        repository.publish_statistics_set(publish.model_copy(update={"manifest_hash": "0" * 64}))
    with pytest.raises(DomainError):
        repository.publish_statistics_set(
            publish.model_copy(update={"id": "bad-statistics", "snapshots": snapshots[:-1]})
        )
    created = repository.create_candidates(
        (
            LexiconCandidateCreate(
                id="candidate-observing",
                run_id="run-1",
                cluster_id="cluster-1",
                proposed_name="情绪价值",
                four_week_occurrences=3,
                four_week_documents=1,
                active_weeks=1,
                stability_score=0.03125,
                statistics_set_id="statistics-1",
                status=LexiconCandidateStatus.OBSERVING,
            ),
        )
    )
    assert created[0].status is LexiconCandidateStatus.OBSERVING
    with pytest.raises(DomainError):
        repository.create_candidates(
            (
                LexiconCandidateCreate(
                    **created[0].model_dump(exclude={"status", "created_at"}),
                    status=LexiconCandidateStatus.OBSERVING,
                ),
            )
        )
    with pytest.raises(DomainError):
        repository.create_candidates(
            (
                LexiconCandidateCreate(
                    id="bad-candidate",
                    run_id="run-1",
                    cluster_id="cluster-x",
                    proposed_name="x",
                    four_week_occurrences=1,
                    four_week_documents=1,
                    active_weeks=1,
                    stability_score=0.1,
                    statistics_set_id="missing",
                    status=LexiconCandidateStatus.PENDING,
                ),
            )
        )

    run = repository.start_or_get_run(_command(), "weekly-lexicon:2026-09-07:lexicon-v1", "a" * 64)
    assert (
        repository.start_or_get_run(
            _command(), "weekly-lexicon:2026-09-07:lexicon-v1", "a" * 64
        ).run_id
        == run.run_id
    )
    with pytest.raises(DomainError) as drift:
        repository.start_or_get_run(_command(), "weekly-lexicon:2026-09-07:lexicon-v1", "b" * 64)
    assert drift.value.code == "immutable_history"

    metadata = storage.ContributionSetRow.metadata
    cases = metadata.tables["video_cases"]
    analyses = metadata.tables["case_analyses"]
    with engine.begin() as connection:
        # 21g 起周批按 (case_id, revision_no) 解析真实修订主键；补真实 users 与修订父行。
        connection.execute(
            insert(metadata.tables["users"]).values(
                id="gwt09-user",
                normalized_email="gwt09@example.test",
                password_hash="fixture-hash",
                role="USER",
                status="enabled",
                token_version=0,
                quota_enabled=False,
            )
        )
        connection.execute(
            insert(cases).values(
                id="weekly-case-1",
                platform="bilibili",
                external_id="BV1weekly001",
                canonical_url="https://www.bilibili.com/video/BV1weekly001",
                title="周词库测试标题",
                description="周词库测试描述",
                transcript="周词库测试字幕",
                collected_at=WEEK_START + timedelta(days=1),
                current_analysis_id="weekly-analysis-1",
            )
        )
        connection.execute(
            insert(metadata.tables["case_revisions"]).values(
                id="00000000000000000000000000000009",
                case_id="weekly-case-1",
                revision_no=1,
                before_json="{}",
                after_json="{}",
                reason="合成修订",
                actor_user_id="gwt09-user",
            )
        )
        connection.execute(
            insert(analyses).values(
                id="weekly-analysis-1",
                case_id="weekly-case-1",
                summary="summary",
                psychology_json="{}",
                evidence_json="[]",
                model_provider="fake",
                model_name="fake",
                prompt_version="v1",
                input_hash="1" * 64,
                version_no=1,
                source_case_revision=1,
                status="SUCCESS",
                job_id=run.job_id,
            )
        )
    manifest = repository.lock_or_load_inputs(run.run_id, WEEK_START, WEEK_END, NOW)
    assert len(manifest.items) == 1 and len(manifest.input_manifest_hash) == 64
    assert repository.lock_or_load_inputs(run.run_id, WEEK_START, WEEK_END, NOW) == manifest
    with pytest.raises(DomainError) as missing_run:
        repository.lock_or_load_inputs("missing-run", WEEK_START, WEEK_END, NOW)
    assert missing_run.value.code == "not_found"

    extraction = WeeklyExtractionBatch(
        run_id=run.run_id,
        input_item_id=manifest.items[0].id,
        case_id=manifest.items[0].case_id,
        model_call_id="model-call-1",
        items=(
            WeeklyExtractionItem(
                surface_form="情绪 价值",
                count=2,
                confidence=0.95,
                evidence=(
                    WeeklyExtractionEvidence(
                        source_type="TRANSCRIPT",
                        source_id="weekly-case-1",
                        field="transcript",
                    ),
                ),
            ),
        ),
    )
    repository.save_extraction_batch(extraction)
    repository.save_extraction_batch(extraction)
    raw_extractions = metadata.tables["raw_term_extractions"]
    with engine.connect() as connection:
        extraction_rows = connection.execute(select(raw_extractions)).mappings().all()
    assert len(extraction_rows) == 1
    assert extraction_rows[0]["normalized_form"] == "情绪价值"
    with pytest.raises(DomainError) as extraction_conflict:
        repository.save_extraction_batch(
            extraction.model_copy(
                update={"items": (extraction.items[0].model_copy(update={"count": 3}),)}
            )
        )
    assert extraction_conflict.value.code == "immutable_history"

    repository.save_extraction_batch(
        WeeklyExtractionBatch(
            run_id=run.run_id,
            input_item_id="missing-input",
            case_id="case",
            model_call_id="model",
            items=(),
        )
    )
    normalization = WeeklyNormalizationBatch(
        run_id=run.run_id,
        clusters=(
            TermClusterUpsert(
                id="weekly-cluster-1",
                representative_name="情绪价值",
                normalized_key="情绪价值",
                linked_term_id=None,
                members=(
                    TermClusterMemberUpsert(
                        surface_form="情绪 价值",
                        normalized_form="情绪价值",
                        merge_method="EXACT_NORMALIZED",
                        merge_confidence=1.0,
                        evidence_json="[]",
                    ),
                ),
            ),
        ),
        contribution_commands=(),
    )
    repository.save_normalization_batch(normalization)
    repository.save_normalization_batch(normalization)
    term_clusters = metadata.tables["term_clusters"]
    term_members = metadata.tables["term_cluster_members"]
    with engine.connect() as connection:
        assert connection.scalar(select(func.count()).select_from(term_clusters)) == 1
        assert connection.scalar(select(func.count()).select_from(term_members)) == 1
    with pytest.raises(DomainError) as normalization_conflict:
        repository.save_normalization_batch(
            normalization.model_copy(
                update={
                    "clusters": (
                        normalization.clusters[0].model_copy(
                            update={"representative_name": "冲突主词"}
                        ),
                    )
                }
            )
        )
    assert normalization_conflict.value.code == "immutable_history"

    repository.save_normalization_batch(
        WeeklyNormalizationBatch(run_id=run.run_id, clusters=(), contribution_commands=())
    )
    step = JobStepResult(job_id=run.job_id, step=PipelineStep.EXTRACT, state=JobState.SUCCESS)
    assert repository.record_weekly_step(step) == step
    assert repository.record_weekly_step(step) == step
    running_step = JobStepResult(
        job_id=run.job_id,
        step=PipelineStep.NORMALIZE,
        state=JobState.RUNNING,
    )
    assert repository.record_weekly_step(running_step) == running_step
    assert (
        repository.record_weekly_step(
            running_step.model_copy(update={"state": JobState.SUCCESS})
        ).state
        is JobState.SUCCESS
    )
    with pytest.raises(DomainError):
        repository.record_weekly_step(
            JobStepResult(job_id=run.job_id, step=PipelineStep.COLLECT, state=JobState.SUCCESS)
        )
    with pytest.raises(DomainError):
        repository.finish_run(run.run_id, JobState.RESUMED, None)
    with pytest.raises(DomainError) as missing_finish:
        repository.finish_run("missing-run", JobState.FAILED, "analysis_persistence_failed")
    assert missing_finish.value.code == "not_found"
    assert (
        repository.finish_run(run.run_id, JobState.FAILED, "analysis_persistence_failed").state
        is JobState.FAILED
    )
    assert (
        repository.finish_run(run.run_id, JobState.FAILED, "analysis_persistence_failed").state
        is JobState.FAILED
    )
    assert (
        repository.start_or_get_run(
            _command(), "weekly-lexicon:2026-09-07:lexicon-v1", "a" * 64
        ).state
        is JobState.FAILED
    )
    resumed = repository.start_or_get_run(
        _command(force_retry_failed=True),
        "weekly-lexicon:2026-09-07:lexicon-v1",
        "a" * 64,
    )
    assert resumed.run_id == run.run_id and resumed.state is JobState.RESUMED
    assert repository.finish_run(run.run_id, JobState.SUCCESS, None).state is JobState.SUCCESS
    assert repository.finish_run(run.run_id, JobState.SUCCESS, None).state is JobState.SUCCESS
    with pytest.raises(DomainError) as terminal_conflict:
        repository.finish_run(run.run_id, JobState.FAILED, "analysis_persistence_failed")
    assert terminal_conflict.value.code == "immutable_history"


class _Card21eLLM(FakeLLM):
    """复用确定性计量结果，仅把证据定位对齐真实输入。"""

    def generate(self, messages: Any, schema: type, task_type: str) -> object:
        """读取输入来源，返回同一心理词及其合法证据定位。"""
        response = super().generate(messages, schema, task_type)
        source = json.loads(messages[-1].content)["sources"][0]
        return response.model_copy(
            update={
                "items": (
                    response.items[0].model_copy(
                        update={
                            "evidence": (
                                response.items[0]
                                .evidence[0]
                                .model_copy(
                                    update={
                                        key: source[key]
                                        for key in ("source_type", "source_id", "field")
                                    }
                                ),
                            )
                        }
                    ),
                )
            }
        )


@pytest.fixture
def card21e_chain(
    tmp_path: Path,
) -> Iterator[tuple[Engine, WeeklyLexiconRepository, FakeLLM, WeeklyLexiconAgent, list[str]]]:
    """创建真实文件库及合法父行，交出仓储、Agent和事务内状态观测。"""
    from sqlalchemy import create_engine

    from app.db.models import ContributionSet

    engine = create_engine(f"sqlite:///{(tmp_path / 'weekly.sqlite').as_posix()}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: sqlite3.Connection, record: object) -> None:
        """仅为新测试连接启用外键；生产连接配置不变。"""
        connection.execute("PRAGMA foreign_keys=ON")
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)

    @event.listens_for(engine, "checkout")
    def assert_foreign_keys(connection: sqlite3.Connection, record: object, proxy: object) -> None:
        """每次借出业务连接都验证外键仍在执行。"""
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)

    metadata = ContributionSet.metadata
    metadata.create_all(engine)
    tables = metadata.tables
    # 先案例、再修订/分析、最后设置current，避免循环引用造成夹具自身的悬空FK。
    with engine.begin() as connection:
        connection.execute(
            insert(tables["users"]).values(
                id="card21e-user",
                normalized_email="card21e@example.test",
                password_hash="fixture-hash",
                role="ADMIN",
                status="ACTIVE",
                token_version=1,
                quota_enabled=False,
            )
        )
        connection.execute(
            insert(tables["job_runs"]).values(
                id="card21e-analysis-job",
                job_type="CASE_ANALYSIS",
                idempotency_key="card21e-analysis",
                status="SUCCESS",
                scheduled_for=NOW,
                attempt=1,
            )
        )
        connection.execute(
            insert(tables["usage_events"]).values(
                id="card21e-usage",
                principal_type="SYSTEM",
                request_id="card21e-extract",
                status="SETTLED",
                counted_requests=0,
                reserved_tokens=0,
                input_tokens=0,
                output_tokens=0,
                estimated_cost=0,
                policy_version="fixture",
            )
        )
        connection.execute(
            insert(tables["model_calls"]).values(
                id="lexicon-fake-attempt-1",
                task_type="WEEKLY_LEXICON_EXTRACT",
                provider="fake",
                model="fake",
                prompt_version="v1",
                input_hash="a" * 64,
                input_tokens=0,
                output_tokens=0,
                cost_estimate=0,
                latency_ms=0,
                status="SUCCESS",
                usage_event_id="card21e-usage",
                attempt_no=1,
            )
        )
        for number in (1, 2):
            case_id, analysis_id = f"card21e-case-{number}", f"card21e-analysis-{number}"
            connection.execute(
                insert(tables["video_cases"]).values(
                    id=case_id,
                    platform="bilibili",
                    external_id=f"card21e-{number}",
                    canonical_url=f"https://example.test/card21e/{number}",
                    title="合成测试标题",
                    collected_at=WEEK_START + timedelta(days=number),
                    revision=number,
                )
            )
            # 修订 id 用固定 32 位 hex 模拟真实 UUID 主键；旧版/当前版都保留。
            for revision in range(1, number + 1):
                revision_id = (
                    f"0000000000000000000000000000000{number}"
                    if revision == number
                    else f"0000000000000000000000000000000a"
                )
                connection.execute(
                    insert(tables["case_revisions"]).values(
                        id=revision_id,
                        case_id=case_id,
                        revision_no=revision,
                        before_json="{}",
                        after_json="{}",
                        reason="合成修订",
                        actor_user_id="card21e-user",
                    )
                )
            connection.execute(
                insert(tables["case_analyses"]).values(
                    id=analysis_id,
                    case_id=case_id,
                    summary="合成分析",
                    psychology_json="{}",
                    evidence_json="[]",
                    model_provider="fake",
                    model_name="fake",
                    prompt_version="v1",
                    input_hash=str(number) * 64,
                    version_no=1,
                    source_case_revision=number,
                    status="SUCCESS",
                    job_id="card21e-analysis-job",
                )
            )
            connection.execute(
                update(tables["video_cases"])
                .where(tables["video_cases"].c.id == case_id)
                .values(current_analysis_id=analysis_id)
            )
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []

    transitions: list[str] = []

    @event.listens_for(engine, "after_cursor_execute")
    def observe_statistics(
        connection: Any,
        cursor: object,
        statement: str,
        parameters: object,
        context: Any,
        executemany: bool,
    ) -> None:
        """在真实SQL执行后读事务内状态，不替换发布方法或事务。"""
        if (
            context.isinsert or context.isupdate
        ) and context.compiled.statement.table.name == "statistics_sets":
            transitions.extend(connection.scalars(select(tables["statistics_sets"].c.status)).all())

    repository = WeeklyLexiconRepository(sessionmaker(bind=engine, expire_on_commit=False))
    llm = _Card21eLLM()
    agent = WeeklyLexiconAgent(repository, llm, FakeClock(), LexiconWeeklyConfig())
    try:
        yield engine, repository, llm, agent, transitions
    finally:
        (tmp_path / "observations.json").write_text(
            json.dumps({"statistics_transitions": transitions}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        engine.dispose()


def _card21e_rows(engine: Engine, table_name: str) -> list[dict[str, Any]]:
    """按主键读取测试表完整行，供发布及历史不变断言复用。"""
    from app.db.models import ContributionSet

    table = ContributionSet.metadata.tables[table_name]
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        return [
            dict(row) for row in connection.execute(select(table).order_by(table.c.id)).mappings()
        ]


def test_card21e_real_fk_chain_publishes(card21e_chain: tuple) -> None:
    """21e-01：两个真实输入经BUILDING原子发布为PUBLISHED，FK无违规。"""
    engine, _, llm, agent, transitions = card21e_chain
    result = agent.run(_command())
    assert result.state is JobState.SUCCESS
    assert result.input_count == 2
    assert result.input_failed_count == 0
    assert result.statistics_set_id is not None
    assert llm.calls == 2
    assert len(_card21e_rows(engine, "weekly_run_inputs")) == 2
    assert len(_card21e_rows(engine, "frequency_contributions")) == 2
    statistics = _card21e_rows(engine, "statistics_sets")
    assert len(statistics) == 1
    assert statistics[0]["id"] == result.statistics_set_id
    assert statistics[0]["status"] == "PUBLISHED"
    assert transitions == ["BUILDING", "PUBLISHED"]


def test_weekly_publish_records_eligible_member_cases(card21e_chain: tuple) -> None:
    """统计集发布必须写入成员案例（statistics_set_cases）：评分的 support_cases 依赖这些行。"""
    engine, _, _, agent, _ = card21e_chain
    result = agent.run(_command())
    assert result.state is JobState.SUCCESS
    assert result.statistics_set_id is not None
    contributions = _card21e_rows(engine, "contribution_sets")
    with engine.connect() as connection:
        members = [
            dict(row)
            for row in connection.execute(text("SELECT * FROM statistics_set_cases")).mappings()
        ]
    assert len(members) == len(contributions) == 2
    assert {row["case_id"] for row in members} == {row["case_id"] for row in contributions}
    assert {row["contribution_set_id"] for row in members} == {row["id"] for row in contributions}
    assert all(row["statistics_set_id"] == result.statistics_set_id for row in members)
    assert all(row["eligible"] == 1 and row["exclusion_reason"] is None for row in members)


@pytest.mark.parametrize("reverse_manifest", [False, True])
@pytest.mark.parametrize("reverse_batches", [False, True])
def test_card21e_source_analysis_uses_matching_input(
    card21e_chain: tuple,
    reverse_manifest: bool,
    reverse_batches: bool,
) -> None:
    """21e-02：真实连表及乱序端口记录均按输入ID关联分析，不按位置。"""
    engine, _, _, agent, _ = card21e_chain
    result = agent.run(_command())
    assert result.state is JobState.SUCCESS
    inputs = {row["id"]: row for row in _card21e_rows(engine, "weekly_run_inputs")}
    contributions = _card21e_rows(engine, "contribution_sets")
    assert len(inputs) == len(contributions) == 2
    assert {row["input_item_id"] for row in contributions} == set(inputs)
    for row in contributions:
        assert row["source_analysis_id"] == inputs[row["input_item_id"]]["analysis_id"]
        assert row["source_analysis_id"] != row["input_item_id"]

    # 独立端口记录只验证映射；与上面的真实发布证据分开，且两种次序独立重排。
    repository = FakeRepository()
    first = repository.manifest.items[0]
    second = first.model_copy(
        update={"id": "input-2", "case_id": "case-2", "analysis_id": "analysis-2"}
    )
    items = (second, first) if reverse_manifest else (first, second)
    repository.manifest = repository.manifest.model_copy(update={"items": items})
    recording_agent = WeeklyLexiconAgent(repository, FakeLLM(), FakeClock(), LexiconWeeklyConfig())
    batches, failed = recording_agent._extract(repository.run, repository.manifest)
    assert failed == 0 and len(batches) == 2
    batches = tuple(reversed(batches)) if reverse_batches else batches
    # 经公开入口录制命令；已有提取批次的重排不改变生产方法及冻结DTO。
    recording_agent._extract = lambda run, manifest: (batches, failed)
    recording_agent.run(_command())
    commands = repository.normalizations[0].contribution_commands
    expected = {item.id: item.analysis_id for item in repository.manifest.items}
    assert len(commands) == 2
    assert {command.input_item_id for command in commands} == set(expected)
    for command in commands:
        assert command.source_analysis_id == expected[command.input_item_id]
        assert command.source_analysis_id != command.input_item_id


def test_card21e_frequency_matches_contribution_composite_fk(card21e_chain: tuple) -> None:
    """21e-03：逐频次检查复合FK四字段及冻结输入分析ID全部一致。"""
    engine, _, _, agent, _ = card21e_chain
    agent.run(_command())
    inputs = {row["id"]: row for row in _card21e_rows(engine, "weekly_run_inputs")}
    contributions = {row["id"]: row for row in _card21e_rows(engine, "contribution_sets")}
    frequencies = _card21e_rows(engine, "frequency_contributions")
    assert len(inputs) == len(contributions) == len(frequencies) == 2
    assert {row["contribution_set_id"] for row in frequencies} == set(contributions)
    for row in frequencies:
        parent = contributions[row["contribution_set_id"]]
        assert (
            row["contribution_set_id"],
            row["case_id"],
            row["week_start"],
            row["source_analysis_id"],
        ) == (
            parent["id"],
            parent["case_id"],
            parent["week_start"],
            parent["source_analysis_id"],
        )
        assert row["source_analysis_id"] == inputs[parent["input_item_id"]]["analysis_id"]
        assert row["occurrence_count"] > 0


def test_card21e_success_replay_does_not_republish(card21e_chain: tuple) -> None:
    """21e-04：真实库同周同版本重放保留原身份、行集合且无额外LLM/发布。"""
    engine, _, llm, agent, transitions = card21e_chain
    first = agent.run(_command())
    assert first.state is JobState.SUCCESS
    names = ("statistics_sets", "contribution_sets", "frequency_contributions")
    before = {name: _card21e_rows(engine, name) for name in names}
    calls, published = llm.calls, transitions.count("PUBLISHED")
    assert calls == 2 and published == 1
    replay = agent.run(_command())
    assert replay.state is JobState.SUCCESS
    assert (replay.job_id, replay.run_id, replay.statistics_set_id) == (
        first.job_id,
        first.run_id,
        first.statistics_set_id,
    )
    assert {name: _card21e_rows(engine, name) for name in names} == before
    assert llm.calls == calls
    assert transitions.count("PUBLISHED") == published


def test_card21e_real_history_conflict_stays_immutable(card21e_chain: tuple) -> None:
    """21e-05：合法FK的已有贡献同身份异载荷仍拒绝，完整旧行不变。"""
    from app.domain.entities import AppendContributionSetCommand, ContributionItem

    engine, repository, _, agent, _ = card21e_chain
    agent.run(_command())
    before = _card21e_rows(engine, "contribution_sets")
    frequencies = _card21e_rows(engine, "frequency_contributions")
    assert len(before) == len(frequencies) == 2
    row = before[0]
    payload = {
        key: row[key] for key in AppendContributionSetCommand.model_fields if key != "contributions"
    }
    payload["contributions"] = tuple(
        ContributionItem(**{key: item[key] for key in ContributionItem.model_fields})
        for item in frequencies
        if item["contribution_set_id"] == row["id"]
    )
    original = AppendContributionSetCommand(**payload)
    changed = original.model_copy(update={"normalization_json": '{"version":"conflict"}'})
    assert changed.id == original.id
    assert changed.normalization_json != original.normalization_json
    with pytest.raises(DomainError) as conflict:
        repository.append_contribution_set(changed)
    assert conflict.value.code == "immutable_history"
    assert "UNIQUE constraint failed" in str(conflict.value.__cause__)
    assert "FOREIGN KEY constraint failed" not in str(conflict.value.__cause__)
    assert _card21e_rows(engine, "contribution_sets") == before
    assert _card21e_rows(engine, "frequency_contributions") == frequencies


def _card21f_rows(engine: Engine, table_name: str) -> list[dict[str, Any]]:
    """按真实主键读取完整行，支持job_steps等复合主键表。"""
    from app.db.models import ContributionSet

    table = ContributionSet.metadata.tables[table_name]
    with engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        return [
            dict(row)
            for row in connection.execute(
                select(table).order_by(*table.primary_key.columns)
            ).mappings()
        ]


@pytest.fixture
def card21f_append(card21e_chain: tuple) -> tuple:
    """复用21e合法父行，交出尚未写入的第二版完整贡献命令。"""
    from app.db.models import ContributionSet

    engine, repository, _, agent, _ = card21e_chain
    assert agent.run(_command()).state is JobState.SUCCESS
    heads = _card21e_rows(engine, "contribution_sets")
    clusters = _card21e_rows(engine, "term_clusters")
    extra = dict(clusters[0])
    extra.update(id="card21f-extra-cluster", normalized_key="第二词", representative_name="第二词")
    with engine.begin() as connection:
        connection.execute(insert(ContributionSet.metadata.tables["term_clusters"]).values(**extra))
    payload = {
        key: heads[0][key]
        for key in AppendContributionSetCommand.model_fields
        if key != "contributions"
    }
    payload.update(
        id="card21f-contribution",
        revision_no=2,
        normalization_json='{"version":"测试"}',
        contributions=(
            ContributionItem(
                id="card21f-member-a",
                cluster_id=clusters[0]["id"],
                occurrence_count=2,
                document_present=1,
            ),
            ContributionItem(
                id="card21f-member-b",
                cluster_id=extra["id"],
                occurrence_count=3,
                document_present=1,
            ),
        ),
    )
    return engine, repository, AppendContributionSetCommand(**payload), heads


@pytest.mark.parametrize("variant", ["multiple", "reordered", "zero", "empty"])
def test_card21f_same_payload_append_is_no_write(
    card21f_append: tuple,
    variant: str,
    tmp_path: Path,
) -> None:
    """21f-01：同载荷第二次追加保留原投影及全行，且不执行任何写SQL。"""
    engine, repository, command, _ = card21f_append
    if variant == "zero":
        command = command.model_copy(
            update={
                "contributions": tuple(
                    item.model_copy(update={"occurrence_count": 0, "document_present": 0})
                    for item in command.contributions
                )
            }
        )
    elif variant == "empty":
        command = command.model_copy(update={"contributions": ()})
    first = repository.append_contribution_set(command)
    assert first.status is ContributionSetStatus.READY
    names = ("contribution_sets", "frequency_contributions")
    before = {name: _card21e_rows(engine, name) for name in names}
    writes: list[str] = []

    def observe_write(
        connection: Any,
        cursor: object,
        statement: str,
        parameters: object,
        context: Any,
        executemany: bool,
    ) -> None:
        """仅监听第二次调用实际执行的全部INSERT/UPDATE/DELETE。"""
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    replay_command = (
        command.model_copy(update={"contributions": tuple(reversed(command.contributions))})
        if variant == "reordered"
        else command
    )
    event.listen(engine, "before_cursor_execute", observe_write)
    try:
        replay = repository.append_contribution_set(replay_command)
    finally:
        event.remove(engine, "before_cursor_execute", observe_write)
    assert replay == first
    assert replay.created_at == first.created_at
    after = {name: _card21e_rows(engine, name) for name in names}
    assert after == before
    for name in names:
        assert len(after[name]) == len(before[name])
        assert {row["id"] for row in after[name]} == {row["id"] for row in before[name]}
    assert len(after["frequency_contributions"]) - len(before["frequency_contributions"]) == 0
    assert writes == []
    (tmp_path / "sql_evidence.json").write_text(
        json.dumps(
            {
                "variant": variant,
                "write_sql_delta": len(writes),
                "frequency_delta": 0,
                "before": before,
                "after": after,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    "field",
    [
        "case_id",
        "week_start",
        "revision_no",
        "input_item_id",
        "source_analysis_id",
        "normalization_json",
        "json_whitespace",
        "supersedes_set_id",
        "id",
        "cluster_id",
        "occurrence_count",
        "document_present",
        "add_member",
        "remove_member",
        "building",
    ],
)
def test_card21f_changed_payload_stays_immutable(card21f_append: tuple, field: str) -> None:
    """21f-02：每个字段和成员集合变化均保留UNIQUE异常链及原完整行。"""
    from app.db.models import ContributionSet

    engine, repository, command, heads = card21f_append
    repository.append_contribution_set(command)
    changes = {
        "case_id": heads[1]["case_id"],
        "week_start": WEEK_START - timedelta(days=7),
        "revision_no": 3,
        "input_item_id": heads[1]["input_item_id"],
        "source_analysis_id": heads[1]["source_analysis_id"],
        "normalization_json": '{"version":"变化"}',
        "json_whitespace": '{ "version":"测试"}',
        "supersedes_set_id": heads[0]["id"],
    }
    if field in changes:
        key = "normalization_json" if field == "json_whitespace" else field
        changed = command.model_copy(update={key: changes[field]})
    elif field == "building":
        # 未完成头即使载荷相同也不能回放为READY，不能吞掉原冲突。
        table = ContributionSet.metadata.tables["contribution_sets"]
        with engine.begin() as connection:
            connection.execute(
                update(table).where(table.c.id == command.id).values(status="BUILDING")
            )
        changed = command
    else:
        members = command.contributions
        if field == "add_member":
            # 原集只留一成员后再多一个，避免把非法重复cluster当作集合增量。
            command = command.model_copy(
                update={"id": "card21f-single", "revision_no": 3, "contributions": members[:1]}
            )
            command = command.model_copy(
                update={
                    "contributions": (
                        members[0].model_copy(update={"id": "card21f-single-member"}),
                    )
                }
            )
            repository.append_contribution_set(command)
            changed = command.model_copy(
                update={
                    "contributions": (
                        *command.contributions,
                        members[1].model_copy(update={"id": "card21f-added-member"}),
                    )
                }
            )
        elif field == "remove_member":
            changed = command.model_copy(update={"contributions": members[:1]})
        else:
            values = {
                "id": "card21f-changed-member",
                "cluster_id": members[1].cluster_id,
                "occurrence_count": 9,
                "document_present": 0,
            }
            # cluster变更使用单成员原集，保证目标cluster合法且不重复。
            if field == "cluster_id":
                command = command.model_copy(
                    update={
                        "id": "card21f-single",
                        "revision_no": 3,
                        "contributions": (
                            members[0].model_copy(update={"id": "card21f-single-member"}),
                        ),
                    }
                )
                repository.append_contribution_set(command)
                members = command.contributions
            changed = command.model_copy(
                update={
                    "contributions": (
                        members[0].model_copy(update={field: values[field]}),
                        *members[1:],
                    )
                }
            )
    names = ("contribution_sets", "frequency_contributions")
    before = {name: _card21e_rows(engine, name) for name in names}
    assert changed.id == command.id
    with pytest.raises(DomainError) as conflict:
        repository.append_contribution_set(changed)
    assert conflict.value.code == "immutable_history"
    assert isinstance(conflict.value.__cause__, IntegrityError)
    assert "UNIQUE constraint failed" in str(conflict.value.__cause__)
    assert "FOREIGN KEY constraint failed" not in str(conflict.value.__cause__)
    assert {name: _card21e_rows(engine, name) for name in names} == before


@pytest.fixture
def card21f_failed(card21e_chain: tuple, monkeypatch: pytest.MonkeyPatch) -> tuple:
    """真实写完两输入及贡献后注入发布前失败，再通过finish_run保存FAILED。"""
    from app.db.models import ContributionSet

    engine, repository, llm, agent, transitions = card21e_chain
    real_publish = repository.publish_statistics_set

    def fail_before_publish(command: object) -> object:
        """仅注入发布前故障；恢复后仍调用真实发布事务。"""
        raise DomainError("statistics_publish_conflict")

    with monkeypatch.context() as patch:
        patch.setattr(repository, "publish_statistics_set", fail_before_publish)
        with pytest.raises(DomainError) as caught:
            agent.run(_command())
        assert caught.value.code == "statistics_publish_conflict"
    weekly = _card21e_rows(engine, "weekly_lexicon_runs")[0]
    failed = repository.finish_run(weekly["id"], JobState.FAILED, caught.value.code)
    assert failed.state is JobState.FAILED
    assert len(_card21e_rows(engine, "contribution_sets")) == 2
    assert len(_card21e_rows(engine, "raw_term_extractions")) == 2
    steps = _card21f_rows(engine, "job_steps")
    assert {row["step_name"] for row in steps} == {"EXTRACT", "NORMALIZE"}
    assert all(row["status"] == "SUCCESS" for row in steps)
    job_states = ["FAILED"]
    weekly_states = ["FAILED"]
    tables = ContributionSet.metadata.tables

    def observe_state(
        connection: Any,
        cursor: object,
        statement: str,
        parameters: object,
        context: Any,
        executemany: bool,
    ) -> None:
        """读取真实事务内任务/周头迁移，区分job RESUMED与周头状态。"""
        if context.isupdate and context.compiled.statement.table.name == "job_runs":
            job_states.append(
                connection.scalar(
                    select(tables["job_runs"].c.status).where(
                        tables["job_runs"].c.id == failed.job_id
                    )
                )
            )
        if context.isupdate and context.compiled.statement.table.name == "weekly_lexicon_runs":
            weekly_states.append(
                connection.scalar(
                    select(tables["weekly_lexicon_runs"].c.status).where(
                        tables["weekly_lexicon_runs"].c.id == failed.run_id
                    )
                )
            )

    event.listen(engine, "after_cursor_execute", observe_state)
    try:
        yield (
            engine,
            repository,
            llm,
            agent,
            transitions,
            failed,
            job_states,
            weekly_states,
            real_publish,
        )
    finally:
        event.remove(engine, "after_cursor_execute", observe_state)


def test_card21f_failed_force_resumes_original_run(card21f_failed: tuple, tmp_path: Path) -> None:
    """21f-03：force复用冻结输入、贡献、提取和成功步骤，原任务最终发布成功。"""
    engine, _, _, agent, transitions, failed, jobs, weekly_states, _ = card21f_failed
    names = (
        "weekly_run_inputs",
        "raw_term_extractions",
        "contribution_sets",
        "frequency_contributions",
    )
    before = {name: _card21e_rows(engine, name) for name in names}
    head = _card21e_rows(engine, "weekly_lexicon_runs")[0]
    steps = _card21f_rows(engine, "job_steps")
    replay = agent.run(_command(force_retry_failed=True))
    assert replay.state is JobState.SUCCESS
    assert (replay.job_id, replay.run_id) == (failed.job_id, failed.run_id)
    assert replay.statistics_set_id is not None
    assert jobs == ["FAILED", "RESUMED", "SUCCESS"]
    assert weekly_states == ["FAILED", "SUCCESS"]
    after = {name: _card21e_rows(engine, name) for name in names}
    assert after == before
    for name in names:
        assert {row["id"] for row in after[name]} == {row["id"] for row in before[name]}
    final_head = _card21e_rows(engine, "weekly_lexicon_runs")[0]
    assert final_head["id"] == head["id"]
    assert final_head["status"] == "SUCCESS"
    for key in ("input_manifest_hash", "input_locked_at", "source_case_count"):
        assert final_head[key] == head[key]
    final_steps = _card21f_rows(engine, "job_steps")
    assert [row for row in final_steps if row["step_name"] in {"EXTRACT", "NORMALIZE"}] == steps
    assert len(_card21e_rows(engine, "weekly_lexicon_runs")) == 1
    assert (
        len(
            [
                row
                for row in _card21e_rows(engine, "job_runs")
                if row["job_type"] == "WEEKLY_LEXICON"
            ]
        )
        == 1
    )
    statistics = _card21e_rows(engine, "statistics_sets")
    assert len(statistics) == 1
    assert statistics[0]["id"] == replay.statistics_set_id
    assert statistics[0]["status"] == "PUBLISHED"
    assert transitions == ["BUILDING", "PUBLISHED"]
    (tmp_path / "force_evidence.json").write_text(
        json.dumps(
            {
                "job_states": jobs,
                "weekly_states": weekly_states,
                "before": before,
                "after": after,
                "steps_before": steps,
                "steps_after": final_steps,
                "statistics": statistics,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )


def test_card21f_failed_without_force_does_not_resume(card21f_failed: tuple) -> None:
    """21f-04：无force返回原FAILED，整个数据库及LLM/发布次数均不变化。"""
    from app.db.models import ContributionSet

    engine, _, llm, agent, transitions, failed, jobs, weekly_states, _ = card21f_failed
    names = tuple(ContributionSet.metadata.tables)
    before = {name: _card21f_rows(engine, name) for name in names}
    calls, published = llm.calls, len(transitions)
    replay = agent.run(_command(force_retry_failed=False))
    assert replay.state is JobState.FAILED
    assert (replay.job_id, replay.run_id) == (failed.job_id, failed.run_id)
    assert {name: _card21f_rows(engine, name) for name in names} == before
    assert llm.calls == calls
    assert len(transitions) == published
    assert jobs == weekly_states == ["FAILED"]


def test_card21f_real_fk_and_clock_window(card21f_failed: tuple, tmp_path: Path) -> None:
    """21f-05：force真实发布按非周一注入钟截取四周窗，查库验证FK与窗口。"""
    engine, repository, llm, _, _, _, _, _, _ = card21f_failed

    class Clock:
        """提供与输入周不同、非零时分秒微秒的UTC时刻。"""

        def now(self) -> datetime:
            """返回星期三的注入时刻，防止误用命令周或漏清时间部分。"""
            return datetime(2026, 9, 23, 13, 17, 41, 123456, tzinfo=UTC)

    agent = WeeklyLexiconAgent(repository, llm, Clock(), LexiconWeeklyConfig())
    result = agent.run(_command(force_retry_failed=True))
    assert result.state is JobState.SUCCESS
    assert result.statistics_set_id is not None
    statistics = _card21e_rows(engine, "statistics_sets")
    assert len(statistics) == 1
    row = statistics[0]
    assert row["id"] == result.statistics_set_id and row["status"] == "PUBLISHED"
    assert row["window_end"] == datetime(2026, 9, 21, tzinfo=UTC)
    assert row["window_start"] == datetime(2026, 8, 24, tzinfo=UTC)
    assert row["window_end"] - row["window_start"] == timedelta(days=28)
    assert row["window_end"] != WEEK_END
    assert _card21e_rows(engine, "contribution_sets")
    assert _card21e_rows(engine, "frequency_contributions")
    with engine.connect() as connection:
        fk = connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one()
        violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    assert fk == 1 and violations == []
    (tmp_path / "window_fk_evidence.json").write_text(
        json.dumps(
            {
                "clock_now": Clock().now(),
                "foreign_keys": fk,
                "foreign_key_check": violations,
                "statistics": statistics,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )


def _card21g_revision_db(
    tmp_path: Path, *, revision: int
) -> tuple[Engine, WeeklyLexiconRepository, str]:
    """构造含旧版+当前版不同 UUID 修订的案例，交出 engine/仓储/run_id。

    为什么：21g 修掉「整数 revision 或 case_id 充修订主键」后，周批必须按
    (case_id, revision_no) 解析真实 UUID。本夹具让同案例同时存在 revision_no=1 与
    revision_no=2 两行不同 UUID，专门验证解析按当前 revision 选择而非取第一行/最大号。
    """
    from sqlalchemy import create_engine

    from app.db.models import ContributionSet

    engine = create_engine(f"sqlite:///{(tmp_path / 'card21g.sqlite').as_posix()}")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: sqlite3.Connection, record: object) -> None:
        connection.execute("PRAGMA foreign_keys=ON")

    metadata = ContributionSet.metadata
    metadata.create_all(engine)
    tables = metadata.tables
    with engine.begin() as connection:
        connection.execute(
            insert(tables["users"]).values(
                id="card21g-user",
                normalized_email="card21g@example.test",
                password_hash="fixture-hash",
                role="ADMIN",
                status="ACTIVE",
                token_version=1,
                quota_enabled=False,
            )
        )
        connection.execute(
            insert(tables["job_runs"]).values(
                id="card21g-analysis-job",
                job_type="CASE_ANALYSIS",
                idempotency_key="card21g-analysis",
                status="SUCCESS",
                scheduled_for=NOW,
                attempt=1,
            )
        )
        case_id, analysis_id = "card21g-case", "card21g-analysis"
        connection.execute(
            insert(tables["video_cases"]).values(
                id=case_id,
                platform="bilibili",
                external_id="card21g-ext",
                canonical_url="https://example.test/card21g",
                title="合成测试标题",
                collected_at=WEEK_START + timedelta(days=1),
                revision=revision,
            )
        )
        connection.execute(
            insert(tables["video_cases"]).values(
                id="card21g-other-case",
                platform="bilibili",
                external_id="card21g-other",
                canonical_url="https://example.test/card21g-other",
                title="干扰案例",
                collected_at=WEEK_START + timedelta(days=1),
                revision=revision,
            )
        )
        # 主 case 的修订行 revision_no 1..revision，各一个独立 UUID。
        for rev_no in range(1, revision + 1):
            connection.execute(
                insert(tables["case_revisions"]).values(
                    id=f"0000000000000000000000000000000{rev_no}",
                    case_id=case_id,
                    revision_no=rev_no,
                    before_json="{}",
                    after_json="{}",
                    reason="合成修订",
                    actor_user_id="card21g-user",
                )
            )
        # 干扰行：other case 也有同 revision_no 的修订，但 UUID/case_id 不同，本身不 eligible。
        connection.execute(
            insert(tables["case_revisions"]).values(
                id="ffffffffffffffffffffffffffffffff",
                case_id="card21g-other-case",
                revision_no=revision,
                before_json="{}",
                after_json="{}",
                reason="干扰修订",
                actor_user_id="card21g-user",
            )
        )
        connection.execute(
            insert(tables["case_analyses"]).values(
                id=analysis_id,
                case_id=case_id,
                summary="合成分析",
                psychology_json="{}",
                evidence_json="[]",
                model_provider="fake",
                model_name="fake",
                prompt_version="v1",
                input_hash="0" * 64,
                version_no=1,
                source_case_revision=revision,
                status="SUCCESS",
                job_id="card21g-analysis-job",
            )
        )
        connection.execute(
            update(tables["video_cases"])
            .where(tables["video_cases"].c.id == case_id)
            .values(current_analysis_id=analysis_id)
        )
    repository = WeeklyLexiconRepository(sessionmaker(bind=engine, expire_on_commit=False))
    run = repository.start_or_get_run(_command(), "card21g-key", "0" * 64)
    return engine, repository, run.run_id


def test_card21g_lock_resolves_revision_uuid(tmp_path: Path) -> None:
    """周批按 (case_id, revision_no) 解析真实修订 UUID，不以最大号或第一行替代。"""
    _, repository, run_id = _card21g_revision_db(tmp_path, revision=2)
    manifest = repository.lock_or_load_inputs(run_id, WEEK_START, WEEK_END, NOW)
    assert len(manifest.items) == 1
    assert manifest.items[0].case_id == "card21g-case"
    # 当前 revision=2，必须解析 revision_no=2 的 UUID，而非 revision_no=1 或 case_id。
    assert manifest.items[0].case_revision_id == "00000000000000000000000000000002"


def test_card21g_missing_revision_rolls_back_entire_manifest(tmp_path: Path) -> None:
    """任一案例缺当前修订时整体 revision_conflict，0 输入新增，不静默丢样本。"""
    engine, repository, run_id = _card21g_revision_db(tmp_path, revision=2)
    from app.db.models import ContributionSet

    tables = ContributionSet.metadata.tables
    with engine.begin() as connection:
        # 让干扰 case 也 eligible（补 current 分析），再删掉它的当前修订行 → 缺行。
        connection.execute(
            insert(tables["case_analyses"]).values(
                id="card21g-other-analysis",
                case_id="card21g-other-case",
                summary="干扰分析",
                psychology_json="{}",
                evidence_json="[]",
                model_provider="fake",
                model_name="fake",
                prompt_version="v1",
                input_hash="1" * 64,
                version_no=1,
                source_case_revision=2,
                status="SUCCESS",
                job_id="card21g-analysis-job",
            )
        )
        connection.execute(
            update(tables["video_cases"])
            .where(tables["video_cases"].c.id == "card21g-other-case")
            .values(current_analysis_id="card21g-other-analysis")
        )
        connection.execute(
            tables["case_revisions"]
            .delete()
            .where(tables["case_revisions"].c.id == "ffffffffffffffffffffffffffffffff")
        )
    with pytest.raises(DomainError) as exc_info:
        repository.lock_or_load_inputs(run_id, WEEK_START, WEEK_END, NOW)
    assert exc_info.value.code == "revision_conflict"
    with engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT COUNT(*) FROM weekly_run_inputs"
        ).scalar_one() == 0


def test_card21g_locked_revision_survives_case_revision_change(tmp_path: Path) -> None:
    """首次冻结后案例增加 revision/换 current 分析，原输入与 manifest 不变。"""
    engine, repository, run_id = _card21g_revision_db(tmp_path, revision=2)
    first = repository.lock_or_load_inputs(run_id, WEEK_START, WEEK_END, NOW)
    from app.db.models import ContributionSet

    tables = ContributionSet.metadata.tables
    with engine.begin() as connection:
        # 正确演进：先建 revision_no=3 的修订行与新 SUCCESS 分析，再切换 current。
        connection.execute(
            insert(tables["case_revisions"]).values(
                id="00000000000000000000000000000003",
                case_id="card21g-case",
                revision_no=3,
                before_json="{}",
                after_json="{}",
                reason="新修订",
                actor_user_id="card21g-user",
            )
        )
        connection.execute(
            insert(tables["case_analyses"]).values(
                id="card21g-analysis-new",
                case_id="card21g-case",
                summary="新分析",
                psychology_json="{}",
                evidence_json="[]",
                model_provider="fake",
                model_name="fake",
                prompt_version="v1",
                input_hash="2" * 64,
                version_no=2,
                source_case_revision=3,
                status="SUCCESS",
                job_id="card21g-analysis-job",
            )
        )
        connection.execute(
            update(tables["video_cases"])
            .where(tables["video_cases"].c.id == "card21g-case")
            .values(revision=3, current_analysis_id="card21g-analysis-new")
        )
    second = repository.lock_or_load_inputs(run_id, WEEK_START, WEEK_END, NOW)
    assert second == first
    assert second.items[0].case_revision_id == "00000000000000000000000000000002"
