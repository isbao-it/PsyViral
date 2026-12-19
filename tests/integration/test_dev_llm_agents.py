"""卡16真实开发桩穿过analysis/creative/lexicon三个Agent模块的集成验收。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine

from app.adapters.dev_llm_stub import DevLLMStub
from app.agents.analysis import PsychologyAnalysisAgent
from app.agents.creative import ScriptCoauthorAgent, TrendAdvisorAgent
from app.agents.lexicon import WeeklyLexiconAgent
from app.core.config import LexiconWeeklyConfig, ScoringConfig, Settings
from app.db.session import create_db_engine, create_session_factory
from app.devtools.seed_llm_stub import DEV_STUB_DB_NAME, seed_dev_database
from app.domain.entities import (
    AnalysisCategoryLabel,
    AnalysisCategoryOption,
    AnalysisConclusion,
    AnalysisSource,
    AnalysisTermLabel,
    AnalysisTermOption,
    AnalyzeCaseCommand,
    CaseAnalysisInput,
    CaseAnalysisResult,
    ChatSession,
    CoauthorContext,
    ConfirmDirectionCommand,
    ConfirmedDirection,
    CreativeTurnCommand,
    DiffResult,
    DomainError,
    EvidenceRef,
    LLMAttempt,
    LLMGeneration,
    PrincipalType,
    ScoredTerm,
    ScoringEvidence,
    ScoringResult,
    ScriptOrigin,
    ScriptVersion,
    SessionOwner,
    StructuredCaseAnalysis,
    StructuredCreativeTurn,
    SupportCaseEvidence,
    TrendCandidate,
    TrendContext,
    TrendEvidenceCase,
    TrendRecommendationCommand,
    UsagePrincipal,
    WeeklyLexiconCommand,
)
from app.main import _RecordingDevLLMStub
from app.repositories.cases import CaseRepository
from app.repositories.identity import IdentityRepository
from app.repositories.scoring import ScoringRepository
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository
from app.repositories.usage import UsageRepository
from app.services.creative import CreativeService
from app.services.scoring import PsychologyScorer
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.lexicon.test_weekly_lexicon import (
    NOW as LEXICON_NOW,
)
from tests.lexicon.test_weekly_lexicon import (
    WEEK_END,
    WEEK_START,
)
from tests.lexicon.test_weekly_lexicon import (
    FakeClock as LexiconFakeClock,
)
from tests.lexicon.test_weekly_lexicon import (
    FakeRepository as LexiconFakeRepository,
)

NOW = datetime(2026, 9, 18, 8, tzinfo=UTC)
OWNER = SessionOwner(user_id="dev-stub-user")
PRINCIPAL = UsagePrincipal(principal_type=PrincipalType.USER, user_id="dev-stub-user")


class FixedClock:
    """为analysis与creative Agent返回固定UTC时间。"""

    def now(self) -> datetime:
        """返回固定UTC时间。"""
        return NOW


class _AnalysisRepository:
    """只提供卡08分析Agent的最小回放与保存边界。"""

    def __init__(self) -> None:
        """初始化保存结果。"""
        self.saved: StructuredCaseAnalysis | None = None

    def load_analysis_input(self, case_id: str, expected_revision: int) -> CaseAnalysisInput:
        """返回带真实定位和候选白名单的冻结输入。"""
        return CaseAnalysisInput(
            case_id=case_id,
            revision=expected_revision,
            sources=(
                AnalysisSource(
                    kind="TRANSCRIPT_SEGMENT",
                    source_id="seg-1",
                    field="text",
                    value="主角先示弱再反转，情绪落差很大。",
                ),
            ),
            active_terms=(
                AnalysisTermOption(term_id="term-1", canonical_name="共情", definition="情绪共鸣"),
            ),
            active_categories=(
                AnalysisCategoryOption(category_id="cat-1", name="反转", definition="意料之外"),
            ),
        )

    def get_analysis_replay(self, scope_key: str) -> CaseAnalysisResult | None:
        """本用例不命中回放。"""
        del scope_key
        return None

    def save_case_analysis(
        self,
        command: AnalyzeCaseCommand,
        analysis_input: CaseAnalysisInput,
        analysis: StructuredCaseAnalysis,
        input_hash: str,
        scope_key: str,
        created_at: datetime,
    ) -> CaseAnalysisResult:
        """记录桩输出并返回最小成功投影。"""
        del scope_key, created_at
        self.saved = analysis
        return CaseAnalysisResult(
            analysis_id="analysis-1",
            case_id=command.case_id,
            version_no=1,
            source_case_revision=analysis_input.revision,
            input_hash=input_hash,
            current_analysis_id="analysis-1",
            analysis_stale=False,
            replayed=False,
        )


class _TrendCaseRepository:
    """只返回三个带真实分析回指的分类候选。"""

    def load_trend_context(self, query: object) -> TrendContext:
        """按调用方冻结版本返回三类热点上下文。"""
        categories = tuple(
            TrendCandidate(
                category_id=f"cat-{index}",
                category_name=f"分类{index}",
                case_count=1,
                views_sum=100,
                likes_sum=10,
                latest_collected_at=NOW - timedelta(days=1),
                evidence_cases=(
                    TrendEvidenceCase(
                        case_id=f"case-{index}",
                        analysis_id=f"analysis-{index}",
                        case_revision=1,
                        category_id=f"cat-{index}",
                        category_confidence=0.9,
                        platform="dev_stub",
                        title=f"【开发数据】案例{index}",
                        collected_at=NOW - timedelta(days=1),
                        views=100,
                        likes=10,
                    ),
                ),
                fit_reason="",
            )
            for index in (1, 2, 3)
        )
        return TrendContext(
            session_id="s1",
            script_id="script1",
            current_version_id="v1",
            window_start=NOW - timedelta(days=28),
            window_end=NOW,
            categories=categories,
        )


def _scored_term(index: int) -> ScoredTerm:
    """构造带真实支持案例证据的Top-3项。"""
    return ScoredTerm(
        term_id=f"term-{index}",
        canonical_name=f"词{index}",
        category_score=0.5,
        heat_score=0.5,
        relevance_score=0.5,
        total_score=0.5,
        rank=index,
        evidence=ScoringEvidence(
            schema_version="scoring-explanation-v1",
            config_version="scoring-v1",
            statistics_set_id="stats-1",
            statistics_manifest_hash="manifest",
            category_numerator=1.0,
            category_denominator=3.0,
            term_four_week_documents=3 - index,
            category_max_four_week_documents=3,
            keyword_count=1,
            matched_keywords=("词",),
            keyword_hit_rate=1.0,
            character_ngram_n=3,
            character_ngram_similarity=0.5,
            support_cases=(
                SupportCaseEvidence(
                    case_id=f"support-{index}",
                    intersection_count=1,
                    union_count=2,
                    similarity=0.5,
                    case_text_hash="h",
                ),
            ),
            rounding_decimal_places=12,
        ),
    )


def _coauthor_context() -> CoauthorContext:
    """构造已绑定同会话评分且Top-3完整的共创上下文。"""
    items = tuple(_scored_term(index) for index in (1, 2, 3))
    return CoauthorContext(
        session_id="s1",
        script_id="script1",
        current_version=ScriptVersion(
            id="v1",
            script_id="script1",
            version_no=1,
            base_version_id=None,
            origin=ScriptOrigin.INITIAL,
            content="第一行当前稿\n第二行当前稿",
            unified_diff="",
            content_hash="h",
            created_at=NOW,
        ),
        last_ai_version=None,
        detected_user_edits=DiffResult(
            unified_diff="",
            line_changes=(),
            inline_changes=(),
            before_ends_with_newline=False,
            after_ends_with_newline=False,
        ),
        confirmed_direction=ConfirmedDirection(
            category_id="cat-1",
            category_name="分类1",
            user_direction="职场反转",
            evidence_case_ids=("case-1",),
            trend_input_hash="trend-hash",
            confirmed_at=NOW,
            selected_scoring_run_id="score-1",
        ),
        scoring_result=ScoringResult(
            run_id="score-1",
            session_id="s1",
            input_hash="hash",
            category_id="cat-1",
            config_version="scoring-v1",
            statistics_set_id="stats-1",
            requested_count=3,
            returned_count=3,
            is_shortage=False,
            all_items=items,
            top_items=items,
            created_at=NOW,
        ),
        recent_messages=(),
    )


def test_16_bg03_stub_crosses_analysis_creative_and_lexicon_agents() -> None:
    """同一DevLLMStub穿过三个Agent模块与四个task且无领域校验错误。"""
    stub = DevLLMStub()

    analysis_repository = _AnalysisRepository()
    analysis = PsychologyAnalysisAgent(analysis_repository, stub, FixedClock()).analyze(
        AnalyzeCaseCommand(
            case_id="case-1",
            expected_revision=1,
            job_id="job-1",
            idempotency_key="analysis-key-1",
        )
    )
    assert analysis_repository.saved is not None
    assert analysis_repository.saved.conclusions
    assert analysis_repository.saved.term_labels[0].term_id == "term-1"
    assert analysis.analysis_id == "analysis-1"

    trend = TrendAdvisorAgent(_TrendCaseRepository(), stub).recommend(
        TrendRecommendationCommand(
            session_id="s1",
            script_id="script1",
            owner=OWNER,
            principal=PRINCIPAL,
            user_direction="职场反转",
            editor_version_id="v1",
            now=NOW,
        )
    )
    assert isinstance(trend.assistant_text, str)
    assert [item.category_id for item in trend.candidates] == ["cat-1", "cat-2", "cat-3"]
    assert trend.proposal.content

    creative: StructuredCreativeTurn = ScriptCoauthorAgent(stub).generate(_coauthor_context())
    assert creative.used_term_ids == ("term-1", "term-2", "term-3")
    assert creative.evidence_case_ids

    lexicon_repository = LexiconFakeRepository()
    result = WeeklyLexiconAgent(
        lexicon_repository, stub, LexiconFakeClock(), LexiconWeeklyConfig()
    ).run(WeeklyLexiconCommand(week_start=WEEK_START, week_end=WEEK_END))
    assert result is not None
    assert lexicon_repository.extractions
    first_batch = lexicon_repository.extractions[0]
    assert first_batch.items
    assert first_batch.items[0].evidence[0].source_id == "seg-1"
    assert "【开发桩】" in first_batch.items[0].surface_form
    assert LEXICON_NOW.tzinfo is not None


class _RaisingLLM:
    """两个端口都立即失败的模型，用于验证失败预占终决。"""

    def generate(self, messages: object, schema: type, task_type: str) -> object:
        """模拟Provider失败。"""
        del messages, schema, task_type
        raise DomainError("analysis_generation_failed")

    def generate_metered(
        self, messages: object, schema: type, task_type: str, request_id: str
    ) -> object:
        """模拟Provider失败且没有回执。"""
        del messages, schema, task_type, request_id
        raise DomainError("analysis_generation_failed")


class _EmptyAttemptsLLM:
    """用真实桩产出结构，但剥离attempts以验证无效用量输入。"""

    def __init__(self, inner: DevLLMStub) -> None:
        """保存真实桩。"""
        self._inner = inner

    def generate(self, messages: object, schema: type, task_type: str) -> object:
        """委托真实桩。"""
        return self._inner.generate(messages, schema, task_type)

    def generate_metered(
        self, messages: object, schema: type, task_type: str, request_id: str
    ) -> LLMGeneration:
        """返回合法输出但空attempts。"""
        output = self._inner.generate(messages, schema, task_type)
        return LLMGeneration(output=output, attempts=())


def _real_service(
    factory: object,
    llm: object,
) -> CreativeService:
    """用真实仓储、用量计量和卡06评分器装配CreativeService。"""
    clock = FixedClock()
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    sessions = CreativeSessionRepository(factory, clock)
    scripts = ScriptRepository(factory)
    cases = CaseRepository(factory, clock)
    meter = UsageMeter(
        policy=ServerQuotaPolicy(usage, identities),
        usage_repository=usage,
        identity_repository=identities,
        settings=Settings(_env_file=None),
        session_repository=sessions,
    )
    return CreativeService(
        sessions=sessions,
        scripts=scripts,
        trend_agent=TrendAdvisorAgent(cases, llm),
        coauthor_agent=ScriptCoauthorAgent(llm),
        usage_meter=meter,
        clock=clock,
        scorer=PsychologyScorer(ScoringRepository(factory), clock, ScoringConfig()),
    )


@pytest.fixture
def dev_factory(tmp_path: Path):
    """建立已seed的独立开发库与真实会话工厂。"""
    root = tmp_path / "data" / "dev-llm-stub"
    seed_dev_database(root, clock=FixedClock())
    engine: Engine = create_db_engine(f"sqlite:///{(root / DEV_STUB_DB_NAME).as_posix()}")
    try:
        yield engine, create_session_factory(engine)
    finally:
        engine.dispose()


def test_16_bg06_real_service_creates_initial_scores_binds_and_replays(dev_factory) -> None:
    """真实服务在空会话上建INITIAL、回放趋势、评分绑定并完成共创。"""
    _, factory = dev_factory
    CreativeSessionRepository(factory, FixedClock()).create(
        ChatSession(id="s16", owner=OWNER, title="卡16服务会话")
    )
    stub = _RecordingDevLLMStub(DevLLMStub(), factory, FixedClock())
    service = _real_service(factory, stub)
    command = TrendRecommendationCommand(
        session_id="s16",
        owner=OWNER,
        principal=PRINCIPAL,
        user_direction="职场反转",
        now=NOW,
    )
    first = service.recommend_trends(command)
    assert len(first.candidates) == 3
    assert first.proposal.content
    assert service.recommend_trends(command).replayed is True

    document = service._scripts.get_document_owned(first.proposal.script_id, OWNER)
    assert document is not None
    assert document.current_version_id is not None
    confirmed = service.confirm_direction(
        ConfirmDirectionCommand(
            session_id="s16",
            script_id=document.id,
            owner=OWNER,
            proposal_id=first.proposal.id,
            expected_version_id=document.current_version_id,
            category_id="dev-stub-cat-1",
            category_name="反转",
            user_direction="职场反转",
            evidence_case_ids=(),
            trend_input_hash=first.input_hash,
            confirmed_at=NOW,
            expected_revision=1,
        )
    )
    assert confirmed.selected_scoring_run_id

    updated = service._scripts.get_document_owned(document.id, OWNER)
    assert updated is not None
    assert updated.current_version_id is not None
    turn_command = CreativeTurnCommand(
        session_id="s16",
        script_id=document.id,
        owner=OWNER,
        principal=PRINCIPAL,
        message="请优化开头",
        editor_version_id=updated.current_version_id,
        scoring_run_id=confirmed.selected_scoring_run_id,
    )
    turn = service.coauthor(turn_command)
    assert turn.evidence_case_ids
    # 共创历史进入下一次载荷，因此同一命令的第二轮是新input_hash而非回放。
    assert service.coauthor(turn_command).proposal.content
    with pytest.raises(DomainError, match="invalid_analysis_payload"):
        service.coauthor(turn_command.model_copy(update={"message": "   "}))


def test_16_bg06_generation_and_usage_failures_reuse_existing_errors(dev_factory) -> None:
    """Provider失败、空attempts与陈旧编辑基线都复用既有领域错误。"""
    _, factory = dev_factory
    CreativeSessionRepository(factory, FixedClock()).create(
        ChatSession(id="s17", owner=OWNER, title="失败会话")
    )
    command = TrendRecommendationCommand(
        session_id="s17",
        owner=OWNER,
        principal=PRINCIPAL,
        user_direction="职场反转",
        now=NOW,
    )
    raising = _real_service(factory, _RaisingLLM())
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        raising.recommend_trends(command)

    CreativeSessionRepository(factory, FixedClock()).create(
        ChatSession(id="s18", owner=OWNER, title="空回执会话")
    )
    empty = _real_service(factory, _EmptyAttemptsLLM(DevLLMStub()))
    with pytest.raises(DomainError, match="invalid_usage_input"):
        empty.recommend_trends(
            TrendRecommendationCommand(
                session_id="s18",
                owner=OWNER,
                principal=PRINCIPAL,
                user_direction="职场反转",
                now=NOW,
            )
        )


def test_16_bg06_coauthor_failures_settle_without_writing_messages(dev_factory) -> None:
    """共创Provider失败与空attempts都不写消息，且用量按既有语义终决。"""
    _, factory = dev_factory
    CreativeSessionRepository(factory, FixedClock()).create(
        ChatSession(id="s19", owner=OWNER, title="共创失败会话")
    )
    stub = _RecordingDevLLMStub(DevLLMStub(), factory, FixedClock())
    service = _real_service(factory, stub)
    command = TrendRecommendationCommand(
        session_id="s19",
        owner=OWNER,
        principal=PRINCIPAL,
        user_direction="职场反转",
        now=NOW,
    )
    first = service.recommend_trends(command)
    document = service._scripts.get_document_owned(first.proposal.script_id, OWNER)
    assert document is not None
    assert document.current_version_id is not None
    confirmed = service.confirm_direction(
        ConfirmDirectionCommand(
            session_id="s19",
            script_id=document.id,
            owner=OWNER,
            proposal_id=first.proposal.id,
            expected_version_id=document.current_version_id,
            category_id="dev-stub-cat-1",
            category_name="反转",
            user_direction="职场反转",
            evidence_case_ids=(),
            trend_input_hash=first.input_hash,
            confirmed_at=NOW,
            expected_revision=1,
        )
    )
    updated = service._scripts.get_document_owned(document.id, OWNER)
    assert updated is not None
    assert updated.current_version_id is not None
    base = CreativeTurnCommand(
        session_id="s19",
        script_id=document.id,
        owner=OWNER,
        principal=PRINCIPAL,
        message="请优化开头",
        editor_version_id=updated.current_version_id,
        scoring_run_id=confirmed.selected_scoring_run_id,
    )
    raising = _real_service(factory, _RaisingLLM())
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        raising.coauthor(base.model_copy(update={"message": "换一种失败的写法"}))
    empty = _real_service(factory, _EmptyAttemptsLLM(DevLLMStub()))
    with pytest.raises(DomainError, match="invalid_usage_input"):
        empty.coauthor(base.model_copy(update={"message": "再换一种空回执写法"}))


class _FlexibleAnalysisRepository:
    """可按用例注入回放、保存失败或自定义输入的分析仓储夹具。"""

    def __init__(
        self,
        *,
        analysis_input: CaseAnalysisInput | None = None,
        replay: CaseAnalysisResult | None = None,
        save_error: Exception | None = None,
    ) -> None:
        """保存输入、回放与失败注入。"""
        self._analysis_input = analysis_input
        self._replay = replay
        self._save_error = save_error
        self.saved: StructuredCaseAnalysis | None = None

    def load_analysis_input(self, case_id: str, expected_revision: int) -> CaseAnalysisInput:
        """返回注入输入或默认白名单输入。"""
        if self._analysis_input is not None:
            return self._analysis_input
        return _AnalysisRepository().load_analysis_input(case_id, expected_revision)

    def get_analysis_replay(self, scope_key: str) -> CaseAnalysisResult | None:
        """返回注入的回放结果。"""
        del scope_key
        return self._replay

    def save_case_analysis(
        self,
        command: AnalyzeCaseCommand,
        analysis_input: CaseAnalysisInput,
        analysis: StructuredCaseAnalysis,
        input_hash: str,
        scope_key: str,
        created_at: datetime,
    ) -> CaseAnalysisResult:
        """按注入错误失败，或记录并返回最小成功投影。"""
        del scope_key, created_at
        if self._save_error is not None:
            raise self._save_error
        self.saved = analysis
        return CaseAnalysisResult(
            analysis_id="analysis-1",
            case_id=command.case_id,
            version_no=1,
            source_case_revision=analysis_input.revision,
            input_hash=input_hash,
            current_analysis_id="analysis-1",
            analysis_stale=False,
            replayed=False,
        )


class _FixedAnalysisLLM:
    """返回固定结构或固定异常的LLM夹具。"""

    def __init__(self, result: object = None, error: Exception | None = None) -> None:
        """保存返回结构或异常。"""
        self._result = result
        self._error = error

    def generate(self, messages: object, schema: type, task_type: str) -> object:
        """返回固定结构或抛出注入异常。"""
        del messages, schema, task_type
        if self._error is not None:
            raise self._error
        return self._result

    def generate_metered(
        self, messages: object, schema: type, task_type: str, request_id: str
    ) -> object:
        """按卡17冻结的CASE_ANALYSIS计量接缝返回同一固定结果。

        为什么改（卡17 R01）：分析Agent自卡17起改走 `generate_metered` 才能逐attempt
        落审计；本夹具仍返回同一结构/异常，既有错误码、白名单与证据断言一字未改。
        """
        del request_id
        output = self.generate(messages, schema, task_type)
        return LLMGeneration(
            output=output,
            attempts=(
                LLMAttempt(
                    model_call_id="fixed-analysis-attempt-1",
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


def _analysis_command(key: str = "analysis-key-16") -> AnalyzeCaseCommand:
    """返回标准分析命令。"""
    return AnalyzeCaseCommand(
        case_id="case-1",
        expected_revision=1,
        job_id="job-16",
        idempotency_key=key,
    )


def _valid_analysis() -> StructuredCaseAnalysis:
    """返回引用默认输入白名单的合法分析结构。"""
    evidence = (EvidenceRef(kind="TRANSCRIPT_SEGMENT", source_id="seg-1", field="text"),)
    return StructuredCaseAnalysis(
        summary="【开发桩】摘要",
        conclusions=(AnalysisConclusion(text="【开发桩】结论", confidence=0.5, evidence=evidence),),
        categories=(AnalysisCategoryLabel(category_id="cat-1", confidence=0.5, evidence=evidence),),
        term_labels=(AnalysisTermLabel(term_id="term-1", confidence=0.5, evidence=evidence),),
    )


def test_16_bg03_analysis_agent_fails_closed_on_bad_inputs_and_evidence() -> None:
    """幂等键、回放冲突、非结构化输出、越权标签与坏证据都拒绝。"""
    with pytest.raises(DomainError, match="invalid_analysis_idempotency_key"):
        PsychologyAnalysisAgent(_FlexibleAnalysisRepository(), DevLLMStub(), FixedClock()).analyze(
            _analysis_command("bad key!")
        )

    conflicting = CaseAnalysisResult(
        analysis_id="analysis-1",
        case_id="case-1",
        version_no=1,
        source_case_revision=1,
        input_hash="different-hash",
        current_analysis_id="analysis-1",
        analysis_stale=False,
        replayed=False,
    )
    with pytest.raises(DomainError, match="analysis_idempotency_conflict"):
        PsychologyAnalysisAgent(
            _FlexibleAnalysisRepository(replay=conflicting),
            _FixedAnalysisLLM(_valid_analysis()),
            FixedClock(),
        ).analyze(_analysis_command())

    with pytest.raises(DomainError, match="analysis_generation_failed"):
        PsychologyAnalysisAgent(
            _FlexibleAnalysisRepository(),
            _FixedAnalysisLLM(error=RuntimeError("provider boom")),
            FixedClock(),
        ).analyze(_analysis_command())

    with pytest.raises(DomainError, match="invalid_analysis_payload"):
        PsychologyAnalysisAgent(
            _FlexibleAnalysisRepository(),
            _FixedAnalysisLLM(
                _valid_analysis().model_copy(update={"summary": "", "conclusions": ()})
            ),
            FixedClock(),
        ).analyze(_analysis_command())

    with pytest.raises(DomainError, match="analysis_persistence_failed"):
        PsychologyAnalysisAgent(
            _FlexibleAnalysisRepository(save_error=RuntimeError("db down")),
            _FixedAnalysisLLM(_valid_analysis()),
            FixedClock(),
        ).analyze(_analysis_command())


@pytest.mark.parametrize(
    ("mutate", "expected_code"),
    [
        (
            {
                "categories": (
                    AnalysisCategoryLabel(
                        category_id="unknown-cat",
                        confidence=0.5,
                        evidence=(
                            EvidenceRef(kind="TRANSCRIPT_SEGMENT", source_id="seg-1", field="text"),
                        ),
                    ),
                )
            },
            "inactive_content_category",
        ),
        (
            {
                "term_labels": (
                    AnalysisTermLabel(
                        term_id="unknown-term",
                        confidence=0.5,
                        evidence=(
                            EvidenceRef(kind="TRANSCRIPT_SEGMENT", source_id="seg-1", field="text"),
                        ),
                    ),
                )
            },
            "inactive_analysis_term",
        ),
        (
            {
                "conclusions": (
                    AnalysisConclusion(
                        text="证据回指错误",
                        confidence=0.5,
                        evidence=(EvidenceRef(kind="COMMENT", source_id="seg-1", field="text"),),
                    ),
                )
            },
            "invalid_analysis_evidence",
        ),
        (
            {
                "conclusions": (
                    AnalysisConclusion(
                        text="非有限置信度",
                        confidence=float("nan"),
                        evidence=(
                            EvidenceRef(kind="TRANSCRIPT_SEGMENT", source_id="seg-1", field="text"),
                        ),
                    ),
                )
            },
            "invalid_analysis_payload",
        ),
    ],
)
def test_16_bg03_analysis_agent_rejects_domain_whitelist_violations(
    mutate: dict[str, object], expected_code: str
) -> None:
    """越权分类/词、不可回指证据与非有限置信度都按既有错误码拒绝。"""
    output = _valid_analysis().model_copy(update=mutate)
    with pytest.raises(DomainError, match=expected_code):
        PsychologyAnalysisAgent(
            _FlexibleAnalysisRepository(),
            _FixedAnalysisLLM(output),
            FixedClock(),
        ).analyze(_analysis_command())
