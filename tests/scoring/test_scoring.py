"""卡06 PsychologyScorer 的定向契约、算法、仓储和性能测试。"""

from __future__ import annotations

import ast
import inspect
import json
import math
import random
import warnings
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from time import perf_counter_ns

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import ScoringConfig
from app.domain import entities, ports
from app.domain.entities import (
    CategoryWeightEvidence,
    DomainError,
    PsychTerm,
    ScoringContext,
    ScoringRequest,
    ScoringResult,
    ScoringTermInput,
    StatisticsSet,
    StatisticsSetCaseInput,
    StatisticsSetStatus,
    SupportCaseInput,
    TermStatus,
)
from app.repositories.scoring import ScoringRepository
from app.services.scoring import PsychologyScorer, _heat_score, _weighted_total

NOW = datetime(2026, 9, 17, 12, tzinfo=UTC)


class FixedClock:
    """为边界测试返回固定 UTC 时间。"""

    def __init__(self, now: datetime = NOW) -> None:
        """保存后续 ``now`` 调用返回的时间。"""
        self.value = now

    def now(self) -> datetime:
        """返回构造时固定的 UTC 时间。"""
        return self.value


class MemoryRepository:
    """用内存状态隔离评分公式，不模拟 SQL 仓储实现。"""

    def __init__(self, context: ScoringContext) -> None:
        """保存测试上下文并记录评分写入。"""
        self.context = context
        self.usable = True
        self.active = True
        self.statistics = context.statistics_set
        self.results: dict[str, ScoringResult] = {}
        self.saved: list[tuple[object, tuple[object, ...]]] = []
        self.fail_save = False
        self.windows: list[tuple[datetime, datetime]] = []

    def session_is_usable(self, session_id: str) -> bool:
        """返回测试指定的会话可用状态。"""
        return self.usable

    def category_is_active(self, category_id: str) -> bool:
        """返回测试指定的分类启用状态。"""
        return self.active

    def get_published_statistics_set(
        self, window_start: datetime, window_end: datetime
    ) -> StatisticsSet | None:
        """记录精确窗口并返回测试统计集。"""
        self.windows.append((window_start, window_end))
        return self.statistics

    def load_scoring_context(self, statistics_set_id: str, category_id: str) -> ScoringContext:
        """返回测试构造的完整评分上下文。"""
        return self.context

    def get_scoring_result(self, run_id: str) -> ScoringResult | None:
        """按运行 ID 返回已保存结果。"""
        return self.results.get(run_id)

    def save_scoring_run(self, run, items) -> None:
        """记录头与明细；测试可注入持久化失败。"""
        if self.fail_save:
            raise DomainError("scoring_persistence_failed")
        self.saved.append((run, items))


def _statistics(set_id: str = "stats-1") -> StatisticsSet:
    """构造已发布、带 manifest 的四周统计集。"""
    return StatisticsSet(
        id=set_id,
        run_id="weekly-1",
        window_start=datetime(2026, 8, 17, tzinfo=UTC),
        window_end=datetime(2026, 9, 14, tzinfo=UTC),
        stats_revision=2,
        eligibility_revision=3,
        rules_json="{}",
        manifest_hash="manifest-1",
        status=StatisticsSetStatus.PUBLISHED,
        created_at=NOW,
        cases=(
            StatisticsSetCaseInput(
                case_id="case-1",
                week_start=datetime(2026, 8, 24, tzinfo=UTC),
                contribution_set_id="contribution-1",
                eligible=True,
                exclusion_reason=None,
            ),
        ),
        snapshots=(),
    )


def _term(
    term_id: str,
    *,
    name: str | None = None,
    cluster_id: str | None = "cluster-1",
    status: TermStatus = TermStatus.ACTIVE,
    approved: bool = True,
) -> PsychTerm:
    """构造正式词，允许覆盖状态和批准信息。"""
    return PsychTerm(
        id=term_id,
        canonical_name=name or term_id,
        normalized_name=name or term_id,
        definition="定义",
        status=status,
        source="SEED",
        cluster_id=cluster_id,
        approved_at=NOW if approved else None,
        approved_by="reviewer" if approved else None,
        created_at=NOW,
    )


def _evidence(
    category_id: str,
    *,
    case_id: str = "case-1",
    analysis_id: str = "analysis-1",
    category_confidence: float = 1.0,
    term_confidence: float = 1.0,
) -> CategoryWeightEvidence:
    """构造一条分类和词置信度联合证据。"""
    return CategoryWeightEvidence(
        case_id=case_id,
        analysis_id=analysis_id,
        category_id=category_id,
        category_confidence=category_confidence,
        term_confidence=term_confidence,
    )


def _input(
    term_id: str,
    *,
    name: str | None = None,
    cluster_id: str | None = "cluster-1",
    documents: int = 1,
    evidence: tuple[CategoryWeightEvidence, ...] | None = None,
    aliases: tuple[str, ...] = (),
    cases: tuple[SupportCaseInput, ...] = (),
    status: TermStatus = TermStatus.ACTIVE,
    approved: bool = True,
) -> ScoringTermInput:
    """构造一个评分候选输入。"""
    return ScoringTermInput(
        term=_term(
            term_id,
            name=name,
            cluster_id=cluster_id,
            status=status,
            approved=approved,
        ),
        aliases=aliases,
        four_week_documents=documents,
        category_evidence=evidence or (_evidence("category-1"),),
        support_cases=cases,
    )


def _score(
    terms: tuple[ScoringTermInput, ...],
    *,
    content: str = "没有命中",
    run_id: str = "run-1",
    clock: FixedClock | None = None,
    config: ScoringConfig | None = None,
) -> tuple[ScoringResult, MemoryRepository]:
    """执行一次内存上下文评分并返回结果与写入记录。"""
    repository = MemoryRepository(ScoringContext(statistics_set=_statistics(), terms=terms))
    scorer = PsychologyScorer(repository, clock or FixedClock(), config or ScoringConfig())
    result = scorer.score(
        ScoringRequest(
            run_id=run_id,
            session_id="session-1",
            category_id="category-1",
            content=content,
        )
    )
    return result, repository


def test_scoring_contracts_layering_and_schema_remain_exact() -> None:
    """GWT-01：DTO、端口、签名、分层和既有物理模型保持冻结。"""
    expected_fields = {
        "ScoringRequest": ("run_id", "session_id", "category_id", "content"),
        "CategoryWeightEvidence": (
            "case_id",
            "analysis_id",
            "category_id",
            "category_confidence",
            "term_confidence",
        ),
        "SupportCaseInput": ("case_id", "text"),
        "ScoringTermInput": (
            "term",
            "aliases",
            "four_week_documents",
            "category_evidence",
            "support_cases",
        ),
        "ScoringContext": ("statistics_set", "terms"),
        "ScoringRunCreate": (
            "id",
            "session_id",
            "input_hash",
            "category_id",
            "config_version",
            "statistics_set_id",
            "created_at",
        ),
        "ScoringItemCreate": (
            "run_id",
            "term_id",
            "category_score",
            "heat_score",
            "relevance_score",
            "total_score",
            "rank",
            "explanation_json",
        ),
        "SupportCaseEvidence": (
            "case_id",
            "intersection_count",
            "union_count",
            "similarity",
            "case_text_hash",
        ),
        "ScoringEvidence": (
            "schema_version",
            "config_version",
            "statistics_set_id",
            "statistics_manifest_hash",
            "category_numerator",
            "category_denominator",
            "term_four_week_documents",
            "category_max_four_week_documents",
            "keyword_count",
            "matched_keywords",
            "keyword_hit_rate",
            "character_ngram_n",
            "character_ngram_similarity",
            "support_cases",
            "rounding_decimal_places",
        ),
        "ScoredTerm": (
            "term_id",
            "canonical_name",
            "category_score",
            "heat_score",
            "relevance_score",
            "total_score",
            "rank",
            "evidence",
        ),
        "ScoringResult": (
            "run_id",
            "session_id",
            "input_hash",
            "category_id",
            "config_version",
            "statistics_set_id",
            "requested_count",
            "returned_count",
            "is_shortage",
            "all_items",
            "top_items",
            "created_at",
        ),
    }
    for name, fields in expected_fields.items():
        assert tuple(getattr(entities, name).model_fields) == fields
    assert {
        name
        for name, value in inspect.getmembers(ports.ScoringRepositoryPort, inspect.isfunction)
        if not name.startswith("_")
    } == {
        "session_is_usable",
        "category_is_active",
        "get_published_statistics_set",
        "load_scoring_context",
        "get_scoring_result",
        "save_scoring_run",
    }
    assert inspect.signature(ports.ClockPort.now) == inspect.Signature(
        [inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD)],
        return_annotation="datetime",
    )
    assert tuple(inspect.signature(PsychologyScorer.__init__).parameters) == (
        "self",
        "repository",
        "clock",
        "config",
    )
    assert tuple(inspect.signature(PsychologyScorer.score).parameters) == ("self", "request")
    tree = ast.parse(Path("app/services/scoring.py").read_text(encoding="utf-8"))
    imports = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name.startswith(("sqlalchemy", "app.db", "fastapi")) for name in imports)


def test_category_and_total_scores_match_exact_weighted_examples() -> None:
    """GWT-02：C 独立加权、重复判定及量化后总分符合精确算例。"""
    evidence = (
        _evidence("category-1", case_id="a"),
        _evidence("category-2", case_id="a"),
    )
    result, _ = _score((_input("term-1", evidence=evidence),))
    assert result.all_items[0].category_score == 0.5
    assert _weighted_total(0.5, 0.25, 0.75, ScoringConfig()) == 0.5125

    duplicate = evidence + (_evidence("category-1", case_id="a", category_confidence=0.5),)
    with pytest.raises(DomainError, match="invalid_score_value"):
        _score((_input("bad", evidence=duplicate),))


def test_heat_uses_exact_latest_published_four_week_set(tmp_path: Path) -> None:
    """GWT-03：UTC 周界和 H 的 log1p 样本按冻结精度执行。"""
    assert math.log1p(3) / math.log1p(8) == pytest.approx(0.6309297535714574, abs=1e-15)
    assert _heat_score(3, 8, ScoringConfig()) == 0.630929753571
    terms = (
        _input("a", cluster_id="ca", documents=3),
        _input("b", cluster_id="cb", documents=8),
    )
    result, repository = _score(terms)
    assert repository.windows == [
        (datetime(2026, 8, 17, tzinfo=UTC), datetime(2026, 9, 14, tzinfo=UTC))
    ]
    assert next(
        item for item in result.all_items if item.term_id == "a"
    ).heat_score == pytest.approx(0.630929753571, rel=0, abs=5e-13)
    before, repo_before = _score(
        terms, clock=FixedClock(datetime(2026, 9, 13, 23, 59, 59, 999999, tzinfo=UTC))
    )
    after, repo_after = _score(terms, clock=FixedClock(datetime(2026, 9, 14, tzinfo=UTC)))
    assert before and after
    assert repo_before.windows[0][1] == datetime(2026, 9, 7, tzinfo=UTC)
    assert repo_after.windows[0][1] == datetime(2026, 9, 14, tzinfo=UTC)

    factory = _database_factory(tmp_path)
    _seed_context(factory)
    sql_repository = ScoringRepository(factory)
    assert sql_repository.session_is_usable("session-1") is True
    assert sql_repository.session_is_usable("missing") is False
    assert sql_repository.category_is_active("category-1") is True
    assert sql_repository.category_is_active("missing") is False
    selected = sql_repository.get_published_statistics_set(
        datetime(2026, 8, 17, tzinfo=UTC), datetime(2026, 9, 14, tzinfo=UTC)
    )
    assert selected is not None
    assert selected.id == "stats-1"
    assert selected.stats_revision == 2
    assert len(selected.cases) == 1
    assert len(selected.snapshots) == 1
    assert (
        sql_repository.get_published_statistics_set(
            datetime(2026, 8, 17, 0, 0, 0, 1, tzinfo=UTC),
            datetime(2026, 9, 14, tzinfo=UTC),
        )
        is None
    )
    loaded = sql_repository.load_scoring_context("stats-1", "category-1")
    assert len(loaded.terms) == 1
    assert loaded.terms[0].aliases == ("规避损失",)
    assert loaded.terms[0].four_week_documents == 3
    assert loaded.terms[0].category_evidence[0].category_confidence == 0.75
    assert loaded.terms[0].category_evidence[0].term_confidence == 0.5
    assert loaded.terms[0].support_cases[0].text == "标题\n简介\n第一段第二段\ntag-a tag-b"


def test_video_tags_without_case_tags_preserves_scoring_contract(tmp_path: Path) -> None:
    """T2：只读真实 video_tags，按字节序拼接且不改写历史评分。"""
    factory = _database_factory(tmp_path)
    _seed_context(factory)
    with factory.begin() as database:
        database.execute(
            text("INSERT INTO video_tags (case_id,normalized_tag) VALUES ('case-1','tag-z')")
        )
        database.execute(
            text(
                "INSERT INTO scoring_runs "
                "(id,session_id,input_hash,category_id,config_version,"
                "statistics_set_id,created_at) "
                "VALUES ('history-run','session-1','history-hash','category-1','old-config',"
                "'stats-old','2026-01-01')"
            )
        )
        database.execute(
            text(
                "INSERT INTO scoring_items "
                "(run_id,term_id,category_score,heat_score,relevance_score,total_score,rank,"
                "explanation_json) VALUES ('history-run','history-term',0.1,0.2,0.3,0.2,1,"
                ":explanation)"
            ),
            {"explanation": '{"history":true}'},
        )
        assert (
            database.scalar(
                text("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='case_tags'")
            )
            == 0
        )
        old_run = tuple(
            database.execute(text("SELECT * FROM scoring_runs WHERE id='history-run'")).one()
        )
        old_item = tuple(
            database.execute(text("SELECT * FROM scoring_items WHERE run_id='history-run'")).one()
        )

    repository = ScoringRepository(factory)
    context = repository.load_scoring_context("stats-1", "category-1")
    support = context.terms[0].support_cases[0]
    assert support.text == "标题\n简介\n第一段第二段\ntag-a tag-b tag-z"
    result = PsychologyScorer(repository, FixedClock(), ScoringConfig()).score(
        ScoringRequest(
            run_id="run-video-tags",
            session_id="session-1",
            category_id="category-1",
            content="标题",
        )
    )
    assert result.run_id == "run-video-tags"
    assert result.config_version == "scoring-v1"
    assert result.input_hash
    assert len(result.top_items) <= 3
    assert len({item.term_id for item in result.top_items}) == len(result.top_items)
    assert result.all_items[0].total_score == pytest.approx(
        0.35 * result.all_items[0].category_score
        + 0.30 * result.all_items[0].heat_score
        + 0.35 * result.all_items[0].relevance_score
    )
    assert result.all_items[0].evidence.config_version == "scoring-v1"

    with factory() as database:
        saved_run = database.execute(
            text("SELECT input_hash,config_version FROM scoring_runs WHERE id='run-video-tags'")
        ).one()
        assert saved_run.input_hash == result.input_hash
        assert saved_run.config_version == "scoring-v1"
        new_item = database.execute(
            text("SELECT explanation_json FROM scoring_items WHERE run_id='run-video-tags'")
        ).scalar_one()
        assert json.loads(new_item)["schema_version"] == "scoring-explanation-v1"
        assert (
            tuple(database.execute(text("SELECT * FROM scoring_runs WHERE id='history-run'")).one())
            == old_run
        )
        assert (
            tuple(
                database.execute(
                    text("SELECT * FROM scoring_items WHERE run_id='history-run'")
                ).one()
            )
            == old_item
        )


def test_relevance_score_and_evidence_match_approved_examples() -> None:
    """GWT-04：规范化关键词、trigram 集合和 Top-3 支持案例均可复算。"""
    cases = tuple(
        SupportCaseInput(case_id=case_id, text=text_value)
        for case_id, text_value in (
            ("c", "alias abce"),
            ("a", "alias abcf"),
            ("b", "完全不同"),
            ("d", "alias abcg"),
        )
    )
    result, _ = _score(
        (_input("term", name="Word", aliases=("ＡＬＩＡＳ",), cases=cases),),
        content="alias，abcd",
    )
    item = result.all_items[0]
    assert item.evidence.keyword_count == 2
    assert item.evidence.matched_keywords == ("alias",)
    assert len(item.evidence.support_cases) == 3
    assert [case.case_id for case in item.evidence.support_cases] == ["a", "c", "d"]
    for case in item.evidence.support_cases:
        expected = 0 if case.union_count == 0 else case.intersection_count / case.union_count
        assert case.similarity == pytest.approx(expected, rel=0, abs=5e-13)
        assert len(case.case_text_hash) == 64
    recomputed = (
        0.6 * item.evidence.keyword_hit_rate + 0.4 * item.evidence.character_ngram_similarity
    )
    assert item.relevance_score == pytest.approx(recomputed, rel=0, abs=5e-13)


def test_empty_or_ineligible_statistics_set_is_rejected() -> None:
    """已发布统计集没有任何 eligible 案例时按缺少周统计拒绝，不得凑 0 分词出结果。"""
    base = _statistics()
    ineligible = base.cases[0].model_copy(update={"eligible": False, "exclusion_reason": "排除"})
    for cases in ((), (ineligible,)):
        stats = base.model_copy(update={"cases": cases})
        repository = MemoryRepository(ScoringContext(statistics_set=stats, terms=(_input("term"),)))
        scorer = PsychologyScorer(repository, FixedClock(), ScoringConfig())
        with pytest.raises(DomainError, match="published_statistics_not_found"):
            scorer.score(
                ScoringRequest(
                    run_id="run-1",
                    session_id="session-1",
                    category_id="category-1",
                    content="内容",
                )
            )


def test_only_active_approved_terms_can_produce_scoring_items() -> None:
    """GWT-05：候选词不得参评，无簇正式词仍以 H=0 参评。"""
    terms = (
        _input("formal", cluster_id=None),
        _input("candidate", status=TermStatus.CANDIDATE, approved=False),
        _input("rejected", status=TermStatus.REJECTED, approved=False),
    )
    result, repository = _score(terms, content="formal")
    assert [item.term_id for item in result.all_items] == ["formal"]
    assert result.all_items[0].heat_score == 0
    assert len(repository.saved[0][1]) == 1


def test_top_three_is_cluster_unique_shortage_aware_and_stable() -> None:
    """GWT-06：四键排序先选簇主词，再连续排名且不足不补位。"""
    base = [
        _input("b", name="hit", cluster_id="same"),
        _input("a", name="hit", cluster_id="same"),
        _input("d", name="miss", cluster_id=None),
    ]
    observed = set()
    for seed in range(20):
        shuffled = base.copy()
        random.Random(seed).shuffle(shuffled)
        result, _ = _score(tuple(shuffled), content="hit")
        observed.add(tuple(item.term_id for item in result.all_items))
        assert [item.rank for item in result.all_items] == [1, 2]
        assert result.requested_count == 3
        assert result.returned_count == 2
        assert result.is_shortage is True
        assert result.top_items == result.all_items
    assert observed == {("a", "d")}


def _database_factory(tmp_path: Path) -> sessionmaker[Session]:
    """建立只含卡06查询所需物理列的真实 SQLite 数据库。"""
    engine = create_engine(f"sqlite:///{tmp_path / 'scoring.db'}", future=True)
    statements = (
        "CREATE TABLE chat_sessions (id TEXT PRIMARY KEY, deleted_at TEXT)",
        "CREATE TABLE content_categories (id TEXT PRIMARY KEY, active INTEGER NOT NULL)",
        (
            "CREATE TABLE statistics_sets (id TEXT PRIMARY KEY, run_id TEXT NOT NULL, "
            "window_start TEXT NOT NULL, window_end TEXT NOT NULL, "
            "stats_revision INTEGER NOT NULL, eligibility_revision INTEGER NOT NULL, "
            "rules_json TEXT NOT NULL, manifest_hash TEXT, status TEXT NOT NULL, "
            "created_at TEXT NOT NULL)"
        ),
        (
            "CREATE TABLE statistics_set_cases (statistics_set_id TEXT, case_id TEXT, "
            "week_start TEXT, contribution_set_id TEXT, eligible INTEGER, "
            "exclusion_reason TEXT)"
        ),
        (
            "CREATE TABLE statistics_set_snapshots (statistics_set_id TEXT, "
            "cluster_id TEXT, week_start TEXT, snapshot_id TEXT)"
        ),
        (
            "CREATE TABLE term_frequency_snapshots (id TEXT PRIMARY KEY, cluster_id TEXT, "
            "week_start TEXT, occurrence_count INTEGER, document_count INTEGER, "
            "representative_name TEXT, computed_at TEXT, stats_revision INTEGER, "
            "eligibility_revision INTEGER)"
        ),
        "CREATE TABLE contribution_sets (id TEXT PRIMARY KEY, source_analysis_id TEXT)",
        (
            "CREATE TABLE psych_terms (id TEXT PRIMARY KEY, canonical_name TEXT, "
            "normalized_name TEXT, definition TEXT, status TEXT, source TEXT, "
            "cluster_id TEXT, approved_at TEXT, approved_by TEXT, created_at TEXT)"
        ),
        (
            "CREATE TABLE psych_synonyms (id TEXT PRIMARY KEY, term_id TEXT, alias TEXT, "
            "normalized_alias TEXT, created_at TEXT)"
        ),
        (
            "CREATE TABLE case_term_labels (case_id TEXT, term_id TEXT, "
            "analysis_id TEXT, confidence REAL)"
        ),
        (
            "CREATE TABLE case_categories (case_id TEXT, category_id TEXT, "
            "analysis_id TEXT, confidence REAL)"
        ),
        "CREATE TABLE video_cases (id TEXT PRIMARY KEY, title TEXT, description TEXT)",
        (
            "CREATE TABLE transcript_segments (id TEXT PRIMARY KEY, case_id TEXT, "
            "seq INTEGER, text TEXT)"
        ),
        (
            "CREATE TABLE video_tags (case_id TEXT, normalized_tag TEXT, "
            "PRIMARY KEY (case_id, normalized_tag), "
            "FOREIGN KEY (case_id) REFERENCES video_cases(id) ON DELETE RESTRICT)"
        ),
        "CREATE INDEX ix_video_tags_normalized_tag ON video_tags(normalized_tag)",
        (
            "CREATE TABLE scoring_runs (id TEXT PRIMARY KEY, session_id TEXT, "
            "input_hash TEXT, category_id TEXT, config_version TEXT, "
            "statistics_set_id TEXT, created_at TEXT)"
        ),
        (
            "CREATE TABLE scoring_items (run_id TEXT, term_id TEXT, category_score REAL, "
            "heat_score REAL, relevance_score REAL, total_score REAL, rank INTEGER, "
            "explanation_json TEXT, PRIMARY KEY(run_id, term_id))"
        ),
    )
    with engine.begin() as database:
        for statement in statements:
            database.execute(text(statement))
    return sessionmaker(bind=engine, expire_on_commit=False)


def _seed_context(factory: sessionmaker[Session]) -> None:
    """写入统计集选择和上下文拼接所需的最小真实行。"""
    with factory.begin() as database:
        database.execute(
            text("INSERT INTO chat_sessions (id,deleted_at) VALUES ('session-1',NULL)")
        )
        database.execute(text("INSERT INTO content_categories (id,active) VALUES ('category-1',1)"))
        for set_id, revision, manifest in (
            ("stats-old", 1, "manifest-old"),
            ("stats-1", 2, "manifest-1"),
        ):
            database.execute(
                text(
                    "INSERT INTO statistics_sets "
                    "(id,run_id,window_start,window_end,stats_revision,eligibility_revision,"
                    "rules_json,manifest_hash,status,created_at) VALUES "
                    "(:id,'weekly-1',:start,:end,:revision,3,'{}',:manifest,'PUBLISHED',:now)"
                ),
                {
                    "id": set_id,
                    "start": datetime(2026, 8, 17, tzinfo=UTC),
                    "end": datetime(2026, 9, 14, tzinfo=UTC),
                    "revision": revision,
                    "manifest": manifest,
                    "now": NOW,
                },
            )
        database.execute(
            text(
                "INSERT INTO contribution_sets (id,source_analysis_id) "
                "VALUES ('contribution-1','analysis-1')"
            )
        )
        database.execute(
            text(
                "INSERT INTO statistics_set_cases "
                "(statistics_set_id,case_id,week_start,contribution_set_id,eligible,"
                "exclusion_reason) "
                "VALUES ('stats-1','case-1',:week,'contribution-1',1,NULL)"
            ),
            {"week": datetime(2026, 9, 7, tzinfo=UTC)},
        )
        database.execute(
            text(
                "INSERT INTO term_frequency_snapshots "
                "(id,cluster_id,week_start,occurrence_count,document_count,representative_name,"
                "computed_at,stats_revision,eligibility_revision) "
                "VALUES ('snapshot-1','cluster-1',:week,4,3,'损失厌恶',:now,2,3)"
            ),
            {"week": datetime(2026, 9, 7, tzinfo=UTC), "now": NOW},
        )
        database.execute(
            text(
                "INSERT INTO statistics_set_snapshots "
                "(statistics_set_id,cluster_id,week_start,snapshot_id) "
                "VALUES ('stats-1','cluster-1',:week,'snapshot-1')"
            ),
            {"week": datetime(2026, 9, 7, tzinfo=UTC)},
        )
        database.execute(
            text(
                "INSERT INTO psych_terms "
                "(id,canonical_name,normalized_name,definition,status,source,cluster_id,"
                "approved_at,approved_by,created_at) VALUES "
                "('term','损失厌恶','损失厌恶','定义','ACTIVE','SEED','cluster-1',"
                ":now,'reviewer',:now)"
            ),
            {"now": NOW},
        )
        database.execute(
            text(
                "INSERT INTO psych_synonyms (id,term_id,alias,normalized_alias,created_at) "
                "VALUES ('synonym-1','term','规避损失','规避损失',:now)"
            ),
            {"now": NOW},
        )
        database.execute(
            text(
                "INSERT INTO case_term_labels (case_id,term_id,analysis_id,confidence) "
                "VALUES ('case-1','term','analysis-1',0.5)"
            )
        )
        database.execute(
            text(
                "INSERT INTO case_categories (case_id,category_id,analysis_id,confidence) "
                "VALUES ('case-1','category-1','analysis-1',0.75)"
            )
        )
        database.execute(
            text("INSERT INTO video_cases (id,title,description) VALUES ('case-1','标题','简介')")
        )
        database.execute(
            text(
                "INSERT INTO transcript_segments (id,case_id,seq,text) VALUES "
                "('segment-2','case-1',2,'第二段'),('segment-1','case-1',1,'第一段')"
            )
        )
        database.execute(
            text(
                "INSERT INTO video_tags (case_id,normalized_tag) VALUES "
                "('case-1','tag-b'),('case-1','tag-a')"
            )
        )


def test_scoring_run_persists_reproducible_header_items_atomically(tmp_path: Path) -> None:
    """GWT-07：规范 hash、同 ID 幂等和头明细事务回滚保持可复现。"""
    result, repository = _score((_input("term", name="损失厌恶"),), content="A\r\nＢ")
    expected_json = (
        '{"category_id":"category-1","config":{"category_weight":0.35,'
        '"character_ngram_n":3,"config_version":"scoring-v1","heat_weight":0.3,'
        '"hot_window_weeks":4,"keyword_weight":0.6,"ngram_weight":0.4,'
        '"relevance_weight":0.35,"score_decimal_places":12,"support_case_limit":3,'
        '"text_normalization_version":"nfkc_casefold_pz_space_v1","top_n":3},'
        '"content":"A\\r\\nＢ","schema_version":"scoring-input-v1",'
        '"session_id":"session-1","statistics_set":{"eligibility_revision":3,'
        '"id":"stats-1","manifest_hash":"manifest-1","stats_revision":2,'
        '"window_end":"2026-09-14T00:00:00.000000Z",'
        '"window_start":"2026-08-17T00:00:00.000000Z"},"terms":[{"aliases":[],'
        '"canonical_name":"损失厌恶","category_evidence":[{"analysis_id":"analysis-1",'
        '"case_id":"case-1","category_confidence":"1.000000000000",'
        '"category_id":"category-1","term_confidence":"1.000000000000"}],'
        '"cluster_id":"cluster-1","four_week_documents":1,"normalized_name":"损失厌恶",'
        '"support_cases":[],"term_id":"term"}]}'
    )
    expected_hash = "0ed299861abcfb8afbfa0f5c26ab3b555cca1903fbcf4b221f0fb8cfb53e0ef8"
    assert __import__("hashlib").sha256(expected_json.encode("utf-8")).hexdigest() == expected_hash
    assert result.input_hash == expected_hash
    run, items = repository.saved[0]
    explanation = json.loads(items[0].explanation_json)
    assert list(explanation) == sorted(explanation)
    assert explanation["schema_version"] == "scoring-explanation-v1"
    assert explanation["ranking"]["rank"] == 1
    repository.results[result.run_id] = result
    replay = PsychologyScorer(repository, FixedClock(), ScoringConfig()).score(
        ScoringRequest(
            run_id="run-1",
            session_id="session-1",
            category_id="category-1",
            content="A\r\nＢ",
        )
    )
    assert replay == result
    assert len(repository.saved) == 1
    with pytest.raises(DomainError, match="scoring_run_conflict"):
        PsychologyScorer(repository, FixedClock(), ScoringConfig()).score(
            ScoringRequest(
                run_id="run-1",
                session_id="session-1",
                category_id="category-1",
                content="changed",
            )
        )

    factory = _database_factory(tmp_path)
    _seed_context(factory)
    sql_repository = ScoringRepository(factory)
    sql_repository.save_scoring_run(run, items)
    stored = sql_repository.get_scoring_result(run.id)
    assert stored is not None
    assert stored.input_hash == run.input_hash
    assert stored.all_items[0].evidence.schema_version == "scoring-explanation-v1"
    sql_repository.save_scoring_run(run, items)
    before = _rows(factory)
    broken = items + (items[0].model_copy(update={"term_id": items[0].term_id}),)
    with pytest.raises(DomainError, match="scoring_run_conflict"):
        sql_repository.save_scoring_run(run.model_copy(update={"input_hash": "different"}), broken)
    assert _rows(factory) == before


def _rows(factory: sessionmaker[Session]) -> tuple[list[tuple], list[tuple]]:
    """从新连接读取评分头和明细的逐行快照。"""
    with factory() as database:
        heads = list(database.execute(text("SELECT * FROM scoring_runs ORDER BY id")).tuples())
        items = list(
            database.execute(text("SELECT * FROM scoring_items ORDER BY run_id, term_id")).tuples()
        )
    return heads, items


def test_numeric_and_empty_input_boundaries_follow_approved_contract() -> None:
    """GWT-08：八个稳定错误码与非法数值均在写入前失败。"""
    base_context = ScoringContext(statistics_set=_statistics(), terms=(_input("term"),))
    scenarios: list[tuple[str, object]] = []

    bad_config = replace(ScoringConfig(), config_version="")
    scenarios.append(
        (
            "invalid_scoring_config",
            lambda: PsychologyScorer(
                MemoryRepository(base_context), FixedClock(), bad_config
            ).score(
                ScoringRequest(
                    run_id="run", session_id="session", category_id="category-1", content="x"
                )
            ),
        )
    )
    scenarios.append(
        (
            "empty_scoring_content",
            lambda: PsychologyScorer(
                MemoryRepository(base_context), FixedClock(), ScoringConfig()
            ).score(
                ScoringRequest(
                    run_id="run",
                    session_id="session",
                    category_id="category-1",
                    content="\u3000\n",
                )
            ),
        )
    )
    for code, attribute in (
        ("session_not_found", "usable"),
        ("content_category_not_found", "active"),
    ):
        repository = MemoryRepository(base_context)
        setattr(repository, attribute, False)
        scenarios.append(
            (
                code,
                lambda repository=repository: PsychologyScorer(
                    repository, FixedClock(), ScoringConfig()
                ).score(
                    ScoringRequest(
                        run_id="run",
                        session_id="session",
                        category_id="category-1",
                        content="x",
                    )
                ),
            )
        )
    missing = MemoryRepository(base_context)
    missing.statistics = None
    scenarios.append(
        (
            "published_statistics_not_found",
            lambda: PsychologyScorer(missing, FixedClock(), ScoringConfig()).score(
                ScoringRequest(
                    run_id="run", session_id="session", category_id="category-1", content="x"
                )
            ),
        )
    )
    invalid_context = ScoringContext(
        statistics_set=_statistics(),
        terms=(_input("term", evidence=(_evidence("category-1", term_confidence=math.nan),)),),
    )
    scenarios.append(
        (
            "invalid_score_value",
            lambda: PsychologyScorer(
                MemoryRepository(invalid_context), FixedClock(), ScoringConfig()
            ).score(
                ScoringRequest(
                    run_id="run", session_id="session", category_id="category-1", content="x"
                )
            ),
        )
    )
    failed = MemoryRepository(base_context)
    failed.fail_save = True
    scenarios.append(
        (
            "scoring_persistence_failed",
            lambda: PsychologyScorer(failed, FixedClock(), ScoringConfig()).score(
                ScoringRequest(
                    run_id="run", session_id="session", category_id="category-1", content="x"
                )
            ),
        )
    )
    for code, action in scenarios:
        with pytest.raises(DomainError, match=code):
            action()


def test_scoring_directed_performance(tmp_path: Path) -> None:
    """PERF：真实 SQLite 连续写1000词，记录30次中位数与nearest-rank p95。"""
    factory = _database_factory(tmp_path)
    sql_repository = ScoringRepository(factory)
    terms = tuple(
        _input(
            f"term-{index:04d}",
            cluster_id=f"cluster-{index:04d}",
            documents=(index % 8) + 1,
        )
        for index in range(1000)
    )
    context = ScoringContext(statistics_set=_statistics(), terms=terms)

    class PerformanceRepository(MemoryRepository):
        """以真实 SQLite 保存评分，同时固定选择已准备的上下文。"""

        def get_scoring_result(self, run_id: str) -> ScoringResult | None:
            """从真实 SQLite 回读已保存运行。"""
            return sql_repository.get_scoring_result(run_id)

        def save_scoring_run(self, run, items) -> None:
            """把头和全部明细交给真实 SQLite 单事务保存。"""
            sql_repository.save_scoring_run(run, items)

    repository = PerformanceRepository(context)
    scorer = PsychologyScorer(repository, FixedClock(), ScoringConfig())
    samples: list[float] = []
    for index in range(33):
        started = perf_counter_ns()
        result = scorer.score(
            ScoringRequest(
                run_id=f"perf-{index}",
                session_id="session-1",
                category_id="category-1",
                content="term",
            )
        )
        elapsed = (perf_counter_ns() - started) / 1_000_000
        assert len(result.all_items) == 1000
        assert len(result.top_items) == 3
        if index >= 3:
            samples.append(elapsed)
    ordered = sorted(samples)
    message = (
        f"scoring_1000_ms={samples}; median={median(samples):.3f}; "
        f"p95={ordered[28]:.3f}; python={'.'.join(map(str, __import__('sys').version_info[:3]))}; "
        f"sqlite={__import__('sqlite3').sqlite_version}; wal=delete; busy_timeout=5000; "
        f"db_bytes={(tmp_path / 'scoring.db').stat().st_size}"
    )
    warnings.warn(message, stacklevel=1)
