"""卡11服务层编排的真SQLite、固定时钟与确定性LLM测试。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.agents.creative import ScriptCoauthorAgent, TrendAdvisorAgent
from app.core.config import ScoringConfig, Settings
from app.domain.entities import (
    AppendUserEditCommand,
    BindScoringRunCommand,
    CategoryWeightEvidence,
    ChatSession,
    ConfirmDirectionCommand,
    ConfirmedDirection,
    CreateInitialScriptCommand,
    CreativeTurnCommand,
    DomainError,
    LLMAttempt,
    LLMGeneration,
    Message,
    PrincipalType,
    PsychTerm,
    ScoringContext,
    ScoringItemCreate,
    ScoringRequest,
    ScoringResult,
    ScoringRunCreate,
    ScoringTermInput,
    SessionOwner,
    StatisticsSet,
    StatisticsSetCaseInput,
    StatisticsSetStatus,
    StructuredCreativeTurn,
    StructuredTrendCandidate,
    StructuredTrendRecommendation,
    SupportCaseInput,
    TermStatus,
    TrendRecommendationCommand,
    UsagePrincipal,
)
from app.repositories.cases import CaseRepository
from app.repositories.identity import IdentityRepository
from app.repositories.scoring import ScoringRepository
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository
from app.repositories.usage import UsageRepository
from app.services.creative import CreativeService
from app.services.scoring import PsychologyScorer
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.repositories.conftest import RepositoryRows

NOW = datetime(2026, 9, 18, 8, tzinfo=UTC)
OWNER = SessionOwner(user_id="u1")
PRINCIPAL = UsagePrincipal(principal_type=PrincipalType.USER, user_id="u1")


class FixedClock:
    """为服务、仓储和用量业务日提供同一个固定UTC时间。"""

    def now(self) -> datetime:
        """返回固定时间。"""
        return NOW


class MeteredLLM:
    """返回确定输出，并把脱敏模型调用写入真实SQLite。"""

    def __init__(
        self,
        rows: RepositoryRows,
        output: Any,
        *,
        before_return: Callable[[], None] | None = None,
        empty_attempts: bool = False,
    ) -> None:
        """保存输出、可选竞态动作与计量回执模式。"""
        self._rows = rows
        self._output = output
        self._before_return = before_return
        self._empty_attempts = empty_attempts
        self.calls: list[tuple[tuple[Message, ...], str, str]] = []

    def generate(self, messages, schema, task_type):  # type: ignore[no-untyped-def]
        """旧入口不应被卡11调用。"""
        del messages, schema, task_type
        raise AssertionError("卡11必须调用generate_metered")

    def generate_metered(
        self, messages, schema, task_type, request_id
    ):  # type: ignore[no-untyped-def]
        """在真实预占之后返回确定输出和一条可信attempt。"""
        del schema
        self.calls.append((tuple(messages), task_type, request_id))
        if isinstance(self._output, Exception):
            raise self._output
        if self._empty_attempts:
            return LLMGeneration(output=self._output, attempts=())

        model_call_id = f"mc-{len(self.calls)}-{request_id[:12]}"
        usage_event_id = self._rows.scalar(
            f"SELECT id FROM usage_events WHERE request_id='{request_id}'"
        )
        assert usage_event_id is not None
        self._rows.insert(
            "model_calls",
            id=model_call_id,
            usage_event_id=usage_event_id,
            attempt_no=1,
            task_type=task_type,
            provider="fake",
            model="fake-v1",
            prompt_version="creative-v1",
            input_hash=request_id,
            input_tokens=11,
            output_tokens=7,
            cost_estimate=0.02,
            latency_ms=1,
            status="SUCCESS",
            created_at=NOW,
        )
        if self._before_return is not None:
            self._before_return()
        return LLMGeneration(
            output=self._output,
            attempts=(
                LLMAttempt(
                    model_call_id=model_call_id,
                    input_tokens=11,
                    output_tokens=7,
                    estimated_cost=0.02,
                    provider_called=True,
                    zero_consumption_proven=False,
                    retryable=False,
                    retry_after_seconds=None,
                ),
            ),
        )


class _SQLiteScoringHarness:
    """向真实评分仓储提供冻结输入，评分结果仍真实写入SQLite。"""

    def __init__(self, repository: ScoringRepository, context: ScoringContext) -> None:
        """保存真实持久化仓储与确定性评分输入。"""
        self._repository = repository
        self._context = context

    def session_is_usable(self, session_id: str) -> bool:
        """本夹具只允许已创建的s1会话。"""
        return session_id == "s1"

    def category_is_active(self, category_id: str) -> bool:
        """本夹具只允许已写入的cat1分类。"""
        return category_id == "cat1"

    def get_published_statistics_set(
        self, window_start: datetime, window_end: datetime
    ) -> StatisticsSet:
        """返回与评分输入绑定的已发布统计集。"""
        del window_start, window_end
        return self._context.statistics_set

    def load_scoring_context(
        self, statistics_set_id: str, category_id: str
    ) -> ScoringContext:
        """返回确定性上下文，同时校验评分器传入的冻结标识。"""
        assert statistics_set_id == self._context.statistics_set.id
        assert category_id == "cat1"
        return self._context

    def get_scoring_result(self, run_id: str) -> ScoringResult | None:
        """通过生产仓储回读已持久化评分。"""
        return self._repository.get_scoring_result(run_id)

    def save_scoring_run(
        self, run: ScoringRunCreate, items: tuple[ScoringItemCreate, ...]
    ) -> None:
        """通过生产仓储原子写入评分头、明细与规范解释JSON。"""
        self._repository.save_scoring_run(run, items)


@pytest.fixture
def creative_db(
    tmp_db: Engine, migration_config: Config
) -> Generator[Engine, None, None]:
    """安装到当前head，供卡11服务层使用完整真实表结构。"""
    command.upgrade(migration_config, "head")
    migration_config.attributes["connection"].commit()
    yield tmp_db


@pytest.fixture
def service_parts(
    creative_db: Engine,
) -> tuple[
    sessionmaker[Session],
    RepositoryRows,
    CreativeSessionRepository,
    ScriptRepository,
    CaseRepository,
    UsageMeter,
    FixedClock,
]:
    """建立真实仓储、会话和用量计量服务。"""
    factory = sessionmaker(creative_db, expire_on_commit=False)
    rows = RepositoryRows(creative_db)
    rows.user("u1")
    clock = FixedClock()
    sessions = CreativeSessionRepository(factory, clock)
    sessions.create(ChatSession(id="s1", owner=OWNER, title="首轮会话"))
    scripts = ScriptRepository(factory)
    cases = CaseRepository(factory, clock)
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    meter = UsageMeter(
        policy=ServerQuotaPolicy(usage, identities),
        usage_repository=usage,
        identity_repository=identities,
        settings=Settings(),
        session_repository=sessions,
    )
    return factory, rows, sessions, scripts, cases, meter, clock


def _service(
    parts: tuple[
        sessionmaker[Session],
        RepositoryRows,
        CreativeSessionRepository,
        ScriptRepository,
        CaseRepository,
        UsageMeter,
        FixedClock,
    ],
    llm: MeteredLLM,
) -> CreativeService:
    """把同一真实仓储组装进CreativeService。"""
    _, _, sessions, scripts, cases, meter, clock = parts
    return CreativeService(
        sessions=sessions,
        scripts=scripts,
        trend_agent=TrendAdvisorAgent(cases, llm),
        coauthor_agent=ScriptCoauthorAgent(llm),
        usage_meter=meter,
        clock=clock,
    )


def _seed_trend(rows: RepositoryRows, engine: Engine) -> None:
    """写入一条窗口内、可见且current成功分析的热点证据。"""
    rows.insert(
        "content_categories", id="cat1", name="反转", definition="反转内容", active=1
    )
    rows.insert(
        "video_cases",
        id="case1",
        platform="bilibili",
        external_id="BV1trend0001",
        canonical_url="https://example.invalid/case1",
        title="真实案例",
        collected_at=NOW - timedelta(days=1),
        views=100,
        likes=20,
        visible=1,
        deleted_at=None,
        revision=1,
        analysis_stale=0,
    )
    rows.insert(
        "job_runs",
        id="job-case1",
        job_type="CASE_ANALYSIS",
        idempotency_key="job-key-case1",
        status="SUCCESS",
        scheduled_for=NOW,
        attempt=1,
        started_at=NOW,
        finished_at=NOW,
    )
    rows.insert(
        "case_analyses",
        id="analysis-case1",
        case_id="case1",
        summary="摘要",
        psychology_json="{}",
        evidence_json="{}",
        model_provider="fake",
        model_name="fake",
        prompt_version="v1",
        input_hash="analysis-hash",
        created_at=NOW,
        version_no=1,
        source_case_revision=1,
        status="SUCCESS",
        job_id="job-case1",
    )
    rows.insert(
        "case_categories",
        case_id="case1",
        category_id="cat1",
        confidence=0.9,
        source="LLM",
        analysis_id="analysis-case1",
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE video_cases SET current_analysis_id='analysis-case1' "
                "WHERE id='case1'"
            )
        )


def _valid_trend_output() -> StructuredTrendRecommendation:
    """构造只引用真实分类与案例的热点输出。"""
    return StructuredTrendRecommendation(
        assistant_text="建议选择反转",
        direction_draft="完整方向稿",
        candidates=(
            StructuredTrendCandidate(
                category_id="cat1",
                category_name="反转",
                evidence_case_ids=("case1",),
                fit_reason="与创作方向匹配",
            ),
        ),
    )


def _trend_command() -> TrendRecommendationCommand:
    """构造首轮尚无剧本文档的热点命令。"""
    return TrendRecommendationCommand(
        session_id="s1",
        owner=OWNER,
        principal=PRINCIPAL,
        user_direction="职场反转",
        category_ids=("cat1",),
        now=NOW,
    )


def _seed_scoring(
    rows: RepositoryRows, factory: sessionmaker[Session]
) -> ScoringResult:
    """用真实评分器与生产仓储在SQLite生成同会话Top-3。"""
    if not rows.rows("SELECT id FROM content_categories WHERE id='cat1'"):
        rows.insert(
            "content_categories",
            id="cat1",
            name="反转",
            definition="反转内容",
            active=1,
        )
    rows.insert(
        "weekly_lexicon_runs",
        id="weekly1",
        week_start=NOW - timedelta(days=7),
        week_end=NOW,
        pipeline_version="v1",
        status="SUCCESS",
        source_case_count=0,
        input_manifest_hash="weekly-manifest",
        input_locked_at=NOW,
        started_at=NOW,
        finished_at=NOW,
        error=None,
    )
    rows.insert(
        "statistics_sets",
        id="stats1",
        run_id="weekly1",
        window_start=NOW - timedelta(days=28),
        window_end=NOW,
        stats_revision=1,
        eligibility_revision=1,
        rules_json="{}",
        manifest_hash="manifest",
        status="PUBLISHED",
        created_at=NOW,
    )
    for rank in range(1, 4):
        term_id = f"term{rank}"
        rows.insert(
            "psych_terms",
            id=term_id,
            canonical_name=term_id,
            normalized_name=term_id,
            definition=f"定义{rank}",
            status="ACTIVE",
            source="SEED",
            cluster_id=None,
            approved_at=NOW,
            approved_by="u1",
            created_at=NOW,
        )
    statistics = StatisticsSet(
        id="stats1",
        run_id="weekly1",
        window_start=NOW - timedelta(days=28),
        window_end=NOW,
        stats_revision=1,
        eligibility_revision=1,
        rules_json="{}",
        manifest_hash="manifest",
        status=StatisticsSetStatus.PUBLISHED,
        created_at=NOW,
        cases=(
            StatisticsSetCaseInput(
                case_id="case-term1",
                week_start=NOW - timedelta(days=7),
                contribution_set_id="contribution1",
                eligible=True,
                exclusion_reason=None,
            ),
        ),
        snapshots=(),
    )
    terms = tuple(
        ScoringTermInput(
            term=PsychTerm(
                id=f"term{rank}",
                canonical_name=f"term{rank}",
                normalized_name=f"term{rank}",
                definition=f"定义{rank}",
                status=TermStatus.ACTIVE,
                source="SEED",
                cluster_id=f"cluster{rank}",
                approved_at=NOW,
                approved_by="u1",
                created_at=NOW,
            ),
            aliases=(),
            four_week_documents=5 - rank,
            category_evidence=(
                CategoryWeightEvidence(
                    case_id=f"case-term{rank}",
                    analysis_id=f"analysis-term{rank}",
                    category_id="cat1",
                    category_confidence=1.0,
                    term_confidence=1.0,
                ),
            ),
            support_cases=(
                SupportCaseInput(
                    case_id=f"case-term{rank}",
                    text=f"term{rank} 反转",
                ),
            ),
        )
        for rank in range(1, 4)
    )
    repository = ScoringRepository(factory)
    result = PsychologyScorer(
        _SQLiteScoringHarness(
            repository,
            ScoringContext(statistics_set=statistics, terms=terms),
        ),
        FixedClock(),
        ScoringConfig(),
    ).score(
        ScoringRequest(
            run_id="score1",
            session_id="s1",
            category_id="cat1",
            content="term1 term2 term3 反转",
        )
    )
    stored = repository.get_scoring_result(result.run_id)
    assert stored is not None
    assert [item.term_id for item in stored.top_items] == ["term1", "term2", "term3"]
    assert all(
        item.evidence.schema_version == "scoring-explanation-v1" for item in stored.top_items
    )
    return stored


def _prepare_coauthor(
    parts: tuple[
        sessionmaker[Session],
        RepositoryRows,
        CreativeSessionRepository,
        ScriptRepository,
        CaseRepository,
        UsageMeter,
        FixedClock,
    ],
    engine: Engine,
) -> None:
    """建立已确认方向、已绑定同会话Top-3的共创前置状态。"""
    factory, rows, sessions, scripts, _, _, _ = parts
    scripts.create_initial(
        CreateInitialScriptCommand(
            script_id="script1",
            session_id="s1",
            owner=OWNER,
            title="首轮会话",
            version_id="v1",
            content="当前剧本",
            content_hash=hashlib.sha256("当前剧本".encode()).hexdigest(),
            created_at=NOW,
        )
    )
    direction = ConfirmedDirection(
        category_id="cat1",
        category_name="反转",
        user_direction="职场反转",
        evidence_case_ids=("case1",),
        trend_input_hash="trend-hash",
        confirmed_at=NOW,
    )
    direction_json = json.dumps(
        direction.model_dump(mode="json", exclude={"selected_scoring_run_id"}),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE chat_sessions SET confirmed_direction_json=:direction, "
                "revision=2 WHERE id='s1'"
            ),
            {"direction": direction_json},
        )
    scoring = _seed_scoring(rows, factory)
    bound = sessions.bind_scoring_run(
        BindScoringRunCommand(
            session_id="s1",
            owner=OWNER,
            scoring_run_id=scoring.run_id,
            expected_revision=2,
        )
    )
    assert bound.selected_scoring_run_id == scoring.run_id


def _valid_coauthor_output() -> StructuredCreativeTurn:
    """构造保持Top-3顺序并引用真实评分证据的共创输出。"""
    return StructuredCreativeTurn(
        assistant_text="已优化",
        complete_script="新完整剧本",
        used_term_ids=("term1", "term2", "term3"),
        evidence_case_ids=("case-term1",),
    )


def _coauthor_command() -> CreativeTurnCommand:
    """构造指向服务端current v1的共创命令。"""
    return CreativeTurnCommand(
        session_id="s1",
        script_id="script1",
        owner=OWNER,
        principal=PRINCIPAL,
        message="请优化开头",
        editor_version_id="v1",
        scoring_run_id="score1",
    )


def test_gwt_11_03_service_creates_initial_replays_and_confirms_direction(
    service_parts: tuple[
        sessionmaker[Session],
        RepositoryRows,
        CreativeSessionRepository,
        ScriptRepository,
        CaseRepository,
        UsageMeter,
        FixedClock,
    ],
    creative_db: Engine,
) -> None:
    """首轮建空正文INITIAL，方向稿基于该版本且同hash回放0写0调用。"""
    _, rows, _, scripts, _, _, _ = service_parts
    _seed_trend(rows, creative_db)
    llm = MeteredLLM(rows, _valid_trend_output())
    service = _service(service_parts, llm)

    first = service.recommend_trends(_trend_command())
    document = scripts.get_document_owned(first.proposal.script_id, OWNER)
    assert document is not None
    versions = scripts.list_versions_owned(document.id, OWNER)
    assert len(versions) == 1
    assert versions[0].content == ""
    assert versions[0].origin.value == "INITIAL"
    assert first.proposal.based_on_version_id == versions[0].id
    assert rows.count("chat_messages") == 2
    assert rows.count("ai_proposals") == 1
    assert rows.rows(
        "SELECT status,input_tokens,output_tokens FROM usage_events"
    ) == [("SETTLED", 11, 7)]

    before = (
        rows.count("script_documents"),
        rows.count("script_versions"),
        rows.count("chat_messages"),
        rows.count("ai_proposals"),
        rows.count("usage_events"),
        len(llm.calls),
    )
    replay = service.recommend_trends(_trend_command())
    assert replay.replayed is True
    assert replay.proposal == first.proposal
    assert (
        rows.count("script_documents"),
        rows.count("script_versions"),
        rows.count("chat_messages"),
        rows.count("ai_proposals"),
        rows.count("usage_events"),
        len(llm.calls),
    ) == before

    confirmed = service.confirm_direction(
        ConfirmDirectionCommand(
            session_id="s1",
            script_id=document.id,
            owner=OWNER,
            proposal_id=first.proposal.id,
            expected_version_id=versions[0].id,
            category_id="cat1",
            category_name="反转",
            user_direction="职场反转",
            evidence_case_ids=("case1",),
            trend_input_hash=first.input_hash,
            confirmed_at=NOW,
            expected_revision=1,
        )
    )
    saved_json = json.loads(
        rows.scalar("SELECT confirmed_direction_json FROM chat_sessions WHERE id='s1'")
    )
    assert confirmed.category_id == "cat1"
    assert saved_json["schema_version"] == "confirmed-direction-v1"
    assert saved_json["trend_input_hash"] == first.input_hash
    updated = scripts.get_document_owned(document.id, OWNER)
    assert updated is not None
    assert updated.current_version_id == updated.last_ai_version_id


@pytest.mark.parametrize(
    ("mode", "expected_code", "expected_status", "expected_model_calls"),
    [
        ("before_provider", "analysis_generation_failed", "RELEASED", 0),
        ("no_candidates", "invalid_analysis_payload", "SETTLED", 1),
        ("empty_attempts", "invalid_usage_input", "RELEASED", 0),
    ],
)
def test_gwt_11_06_service_finalizes_failed_generation_usage(
    service_parts: tuple[
        sessionmaker[Session],
        RepositoryRows,
        CreativeSessionRepository,
        ScriptRepository,
        CaseRepository,
        UsageMeter,
        FixedClock,
    ],
    creative_db: Engine,
    mode: str,
    expected_code: str,
    expected_status: str,
    expected_model_calls: int,
) -> None:
    """未调用时释放，已调用但输出非法时结算，失败均不写消息与提案。"""
    _, rows, _, _, _, _, _ = service_parts
    if mode != "no_candidates":
        _seed_trend(rows, creative_db)
    if mode == "before_provider":
        output: Any = DomainError("analysis_generation_failed")
    elif mode == "no_candidates":
        output = _valid_trend_output()
    else:
        output = _valid_trend_output()
    llm = MeteredLLM(rows, output, empty_attempts=mode == "empty_attempts")

    with pytest.raises(DomainError, match=expected_code):
        _service(service_parts, llm).recommend_trends(_trend_command())

    assert rows.scalar("SELECT status FROM usage_events") == expected_status
    assert rows.count("model_calls") == expected_model_calls
    assert rows.count("chat_messages") == 0
    assert rows.count("ai_proposals") == 0


def test_gwt_11_05_service_coauthor_persists_one_complete_turn(
    service_parts: tuple[
        sessionmaker[Session],
        RepositoryRows,
        CreativeSessionRepository,
        ScriptRepository,
        CaseRepository,
        UsageMeter,
        FixedClock,
    ],
    creative_db: Engine,
) -> None:
    """共创成功单事务写两消息和一个PENDING完整剧本，current保持不变。"""
    _, rows, _, scripts, _, _, _ = service_parts
    _prepare_coauthor(service_parts, creative_db)
    llm = MeteredLLM(rows, _valid_coauthor_output())

    result = _service(service_parts, llm).coauthor(_coauthor_command())

    assert result.proposal.content == "新完整剧本"
    assert result.proposal.decision.value == "PENDING"
    assert [item.term_id for item in result.selected_psychology] == [
        "term1",
        "term2",
        "term3",
    ]
    assert result.evidence_case_ids == ("case-term1",)
    assert rows.count("chat_messages") == 2
    assert rows.count("ai_proposals") == 1
    document = scripts.get_document_owned("script1", OWNER)
    assert document is not None
    assert document.current_version_id == "v1"
    assert document.last_ai_version_id is None
    assert rows.scalar("SELECT status FROM usage_events") == "SETTLED"


def test_gwt_11_07_service_settles_late_generation_after_user_edit_wins(
    service_parts: tuple[
        sessionmaker[Session],
        RepositoryRows,
        CreativeSessionRepository,
        ScriptRepository,
        CaseRepository,
        UsageMeter,
        FixedClock,
    ],
    creative_db: Engine,
) -> None:
    """模型调用中USER_EDIT推进current，迟到结果0写业务行但用量SETTLED。"""
    _, rows, _, scripts, _, _, _ = service_parts
    _prepare_coauthor(service_parts, creative_db)

    def user_edit_wins() -> None:
        scripts.append_user_edit(
            AppendUserEditCommand(
                script_id="script1",
                owner=OWNER,
                expected_version_id="v1",
                new_version_id="v-user",
                content="用户刚保存的正文",
                unified_diff="用户修改",
                content_hash=hashlib.sha256("用户刚保存的正文".encode()).hexdigest(),
                created_at=NOW + timedelta(seconds=1),
            )
        )

    llm = MeteredLLM(rows, _valid_coauthor_output(), before_return=user_edit_wins)
    with pytest.raises(DomainError, match="proposal_version_conflict"):
        _service(service_parts, llm).coauthor(_coauthor_command())

    document = scripts.get_document_owned("script1", OWNER)
    assert document is not None
    assert document.current_version_id == "v-user"
    assert rows.count("chat_messages") == 0
    assert rows.count("ai_proposals") == 0
    assert rows.scalar("SELECT status FROM usage_events") == "SETTLED"
    assert rows.rows(
        "SELECT input_tokens,output_tokens,estimated_cost FROM usage_events"
    ) == [(11, 7, 0.02)]
