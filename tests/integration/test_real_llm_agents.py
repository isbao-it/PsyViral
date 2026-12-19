"""卡17同一真实适配器穿过analysis/lexicon/creative三个Agent与四个task的集成验收。

传输仍用 `httpx.MockTransport` 与假sleeper：不联网、不构造开发桩、不读工作区 `.env`。
四份响应按调用顺序注入，周词库响应从当次请求载荷里取真实证据定位，模拟真实模型只回可回指证据。
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from alembic import command
from pydantic import SecretStr
from sqlalchemy import Engine, text

from app.adapters.dev_llm_stub import DevLLMStub
from app.adapters.openai_compatible_llm import OpenAICompatibleLLM
from app.agents.analysis import PsychologyAnalysisAgent
from app.agents.creative import ScriptCoauthorAgent, TrendAdvisorAgent
from app.agents.lexicon import WeeklyLexiconAgent
from app.core.config import LexiconWeeklyConfig, Settings
from app.db.session import create_session_factory
from app.domain.entities import (
    AnalyzeCaseCommand,
    ChatSession,
    DomainError,
    PrincipalType,
    SessionOwner,
    TrendRecommendationCommand,
    UsagePrincipal,
    WeeklyLexiconCommand,
)
from app.main import SystemClock, _AuditedOpenAICompatibleLLM
from app.repositories.cases import CaseRepository
from app.repositories.identity import IdentityRepository
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository
from app.repositories.usage import UsageRepository
from app.services.creative import CreativeService
from app.services.usage import ServerQuotaPolicy, UsageMeter
from tests.integration.test_dev_llm_agents import (
    NOW,
    OWNER,
    PRINCIPAL,
    FixedClock,
    _AnalysisRepository,
    _coauthor_context,
    _TrendCaseRepository,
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

_BASE_URL = "https://llm.example.test/v1"
_URL = f"{_BASE_URL}/chat/completions"

_EVIDENCE = {"kind": "TRANSCRIPT_SEGMENT", "source_id": "seg-1", "field": "text"}
_ANALYSIS_CONTENT = json.dumps(
    {
        "summary": "真实模型摘要",
        "conclusions": [{"text": "结论", "confidence": 0.5, "evidence": [_EVIDENCE]}],
        "categories": [{"category_id": "cat-1", "confidence": 0.5, "evidence": [_EVIDENCE]}],
        "term_labels": [{"term_id": "term-1", "confidence": 0.5, "evidence": [_EVIDENCE]}],
    },
    ensure_ascii=False,
)
_TREND_CONTENT = json.dumps(
    {
        "assistant_text": "热点回复",
        "direction_draft": "方向稿正文",
        "candidates": [
            {
                "category_id": f"cat-{index}",
                "category_name": f"分类{index}",
                "evidence_case_ids": [f"case-{index}"],
                "fit_reason": "与输入方向一致",
            }
            for index in (1, 2, 3)
        ],
    },
    ensure_ascii=False,
)
_CREATIVE_CONTENT = json.dumps(
    {
        "assistant_text": "共创回复",
        "complete_script": "第一行当前稿\n第二行当前稿\n新增段落",
        "used_term_ids": ["term-1", "term-2", "term-3"],
        "evidence_case_ids": ["support-1"],
    },
    ensure_ascii=False,
)


def _settings() -> Settings:
    """返回合法真实Provider配置，密钥取deepseek来源且不读工作区 `.env`。"""
    return Settings(
        _env_file=None,
        llm_provider="openai_compatible",
        llm_base_url=_BASE_URL,
        llm_api_key_source="deepseek",
        deepseek_api_key=SecretStr("card17-integration-key"),
        llm_input_price_per_million=1.0,
        llm_output_price_per_million=2.0,
        llm_price_source="https://llm.example.test/pricing@2026-09-21",
        batch_model="deepseek-chat",
        creative_model="deepseek-chat",
    )


def _analysis_content(body: dict[str, Any]) -> str:
    """分析task返回固定合法结构。"""
    del body
    return _ANALYSIS_CONTENT


def _trend_content(body: dict[str, Any]) -> str:
    """热点task返回三类真实证据候选。"""
    del body
    return _TREND_CONTENT


def _creative_content(body: dict[str, Any]) -> str:
    """共创task返回固定Top-3与真实支持案例。"""
    del body
    return _CREATIVE_CONTENT


def _lexicon_builder(captured: dict[str, str]) -> Callable[[dict[str, Any]], str]:
    """构造只回应当次请求真实证据定位的周词库响应构造器。"""

    def build(body: dict[str, Any]) -> str:
        payload = json.loads(body["messages"][-1]["content"])
        source = payload["sources"][0]
        captured["source_id"] = source["source_id"]
        return json.dumps(
            {
                "items": [
                    {
                        "surface_form": "真实词",
                        "count": 2,
                        "confidence": 0.8,
                        "evidence": [
                            {
                                "source_type": source["source_type"],
                                "source_id": source["source_id"],
                                "field": source["field"],
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        )

    return build


class _Sleeper:
    """收集退避秒数的假sleeper，保证不出现真实墙钟等待。"""

    def __init__(self) -> None:
        """初始化空记录。"""
        self.waits: list[float] = []

    def __call__(self, seconds: float) -> None:
        """记录一次退避请求。"""
        self.waits.append(seconds)


class _Routing:
    """按调用顺序返回四个task响应的MockTransport外壳。"""

    def __init__(self, builders: tuple[Callable[[dict[str, Any]], str], ...]) -> None:
        """保存按顺序弹出的响应构造器。"""
        self.requests: list[httpx.Request] = []
        self._builders = list(builders)

    def handler(self, request: httpx.Request) -> httpx.Response:
        """记录请求并按顺序返回兼容成功响应。"""
        self.requests.append(request)
        body = json.loads(request.content.decode("utf-8"))
        content = self._builders.pop(0)(body)
        return httpx.Response(
            200,
            json={
                "id": "resp-integration",
                "choices": [{"message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6},
            },
        )


@pytest.fixture
def llm_db(tmp_db: Engine, migration_config) -> Engine:
    """安装全部迁移的临时SQLite，供model_calls与usage_events审计断言。"""
    command.upgrade(migration_config, "head")
    migration_config.attributes["connection"].commit()
    return tmp_db


def _rows(db: Engine, statement: str) -> list[Any]:
    """执行只读SQL并返回全部行。"""
    with db.connect() as connection:
        return list(connection.execute(text(statement)))


def test_17_bg07_mocked_real_adapter_crosses_analysis_lexicon_and_creative_agents(
    llm_db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一真实adapter+MockTransport穿过四task，产出过领域校验且审计闭合、零真网。"""
    socket_calls: list[object] = []
    captured: dict[str, str] = {}

    def blocked(self: socket.socket, address: object) -> None:
        socket_calls.append(address)
        raise AssertionError("真实适配器集成测试不得建立socket")

    monkeypatch.setattr(socket.socket, "connect", blocked)

    def forbidden_stub(self: DevLLMStub) -> None:
        raise AssertionError("真实Provider链路不得构造开发桩")

    monkeypatch.setattr(DevLLMStub, "__init__", forbidden_stub)

    routing = _Routing(
        (_analysis_content, _trend_content, _creative_content, _lexicon_builder(captured))
    )
    settings = _settings()
    factory = create_session_factory(llm_db)
    adapter = OpenAICompatibleLLM(
        settings,
        transport=httpx.MockTransport(routing.handler),
        sleeper=_Sleeper(),
        monotonic=lambda: 0.0,
    )
    audited = _AuditedOpenAICompatibleLLM(adapter, factory, SystemClock(), settings)

    analysis_repository = _AnalysisRepository()
    analysis = PsychologyAnalysisAgent(analysis_repository, audited, FixedClock()).analyze(
        AnalyzeCaseCommand(
            case_id="case-1",
            expected_revision=1,
            job_id="job-17",
            idempotency_key="analysis-key-17",
        )
    )
    assert analysis_repository.saved is not None
    assert analysis_repository.saved.conclusions
    assert analysis_repository.saved.term_labels[0].term_id == "term-1"

    trend = TrendAdvisorAgent(_TrendCaseRepository(), audited).recommend(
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
    assert [item.category_id for item in trend.candidates] == ["cat-1", "cat-2", "cat-3"]
    assert trend.proposal.content == "方向稿正文"

    creative = ScriptCoauthorAgent(audited).generate(_coauthor_context())
    assert creative.used_term_ids == ("term-1", "term-2", "term-3")
    assert creative.evidence_case_ids == ("support-1",)

    lexicon_repository = LexiconFakeRepository()
    WeeklyLexiconAgent(lexicon_repository, audited, LexiconFakeClock(), LexiconWeeklyConfig()).run(
        WeeklyLexiconCommand(week_start=WEEK_START, week_end=WEEK_END)
    )
    assert lexicon_repository.extractions
    first_batch = lexicon_repository.extractions[0]
    assert first_batch.items[0].surface_form == "真实词"
    assert captured["source_id"]
    assert first_batch.items[0].evidence[0].source_id == captured["source_id"]

    assert socket_calls == []
    assert [str(item.url) for item in routing.requests] == [_URL] * 4
    assert len(routing.requests) == 4

    calls = _rows(
        llm_db,
        "SELECT id, task_type, model, status, usage_event_id, attempt_no FROM model_calls"
        " ORDER BY rowid",
    )
    assert len(calls) == 4
    assert [row.task_type for row in calls] == [
        "CASE_ANALYSIS",
        "TREND_ADVISOR",
        "SCRIPT_COAUTHOR",
        "WEEKLY_LEXICON_EXTRACT",
    ]
    assert {row.model for row in calls} == {"deepseek-chat"}
    assert {row.status for row in calls} == {"SUCCESS"}
    assert all(row.attempt_no == 1 for row in calls)

    by_task = {row.task_type: row for row in calls}
    assert by_task["WEEKLY_LEXICON_EXTRACT"].id == first_batch.model_call_id
    weekly_events = _rows(
        llm_db,
        "SELECT principal_type, status FROM usage_events"
        f" WHERE id = '{by_task['WEEKLY_LEXICON_EXTRACT'].usage_event_id}'",
    )
    assert [(row.principal_type, row.status) for row in weekly_events] == [("SYSTEM", "SETTLED")]

    analysis_events = _rows(
        llm_db,
        "SELECT principal_type, status, input_tokens FROM usage_events"
        f" WHERE request_id = '{analysis.input_hash}'",
    )
    assert [(row.principal_type, row.status, row.input_tokens) for row in analysis_events] == [
        ("SYSTEM", "SETTLED", 12)
    ]

    visible = json.dumps([tuple(row) for row in calls], ensure_ascii=False, default=str)
    assert "card17-integration-key" not in visible


def test_17_bg06_creative_real_failure_settles_conservatively(llm_db: Engine) -> None:
    """创作进入真实端口后失败按“可能已调用”保守结算，不把未知消耗释放成零消耗。"""
    factory = create_session_factory(llm_db)
    owner = SessionOwner(user_id="user-17")
    principal = UsagePrincipal(principal_type=PrincipalType.USER, user_id="user-17")
    with llm_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, normalized_email, password_hash, role, status,"
                " token_version, quota_enabled, created_at) VALUES"
                " ('user-17', 'u17@test', 'h', 'USER', 'ACTIVE', 1, 0, '2026-09-21T00:00:00+00:00')"
            )
        )
    clock = SystemClock()
    sessions = CreativeSessionRepository(factory, clock)
    sessions.create(ChatSession(id="s17", owner=owner, title="真实失败会话"))

    settings = _settings()
    adapter = OpenAICompatibleLLM(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(500, json={})),
        sleeper=_Sleeper(),
        monotonic=lambda: 0.0,
    )
    identities = IdentityRepository(factory)
    usage = UsageRepository(factory)
    audited = _AuditedOpenAICompatibleLLM(adapter, factory, clock, settings)
    service = CreativeService(
        sessions=sessions,
        scripts=ScriptRepository(factory),
        trend_agent=TrendAdvisorAgent(CaseRepository(factory, clock), audited),
        coauthor_agent=ScriptCoauthorAgent(audited),
        usage_meter=UsageMeter(
            policy=ServerQuotaPolicy(usage, identities),
            usage_repository=usage,
            identity_repository=identities,
            settings=settings,
            session_repository=sessions,
        ),
        clock=clock,
        conservative_failure_settlement=True,
    )

    with pytest.raises(DomainError, match="analysis_generation_failed"):
        service.recommend_trends(
            TrendRecommendationCommand(
                session_id="s17",
                owner=owner,
                principal=principal,
                user_direction="职场反转",
                now=NOW,
            )
        )

    # 两次真实5xx attempt都要留痕；预占按“可能已调用”结算一次，而不是释放。
    calls = _rows(llm_db, "SELECT id, status FROM model_calls ORDER BY rowid")
    assert len(calls) == 2
    assert {row.status for row in calls} == {"FAILED"}
    events = _rows(
        llm_db,
        "SELECT status, counted_requests, input_tokens FROM usage_events"
        " WHERE principal_type='USER'",
    )
    assert [(row.status, row.counted_requests, row.input_tokens) for row in events] == [
        ("SETTLED", 1, 0)
    ]
    assert _rows(llm_db, "SELECT id FROM chat_messages") == []
