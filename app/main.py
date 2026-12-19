"""卡12 FastAPI 应用工厂与唯一生产组合根（含卡16开发桩与卡17真实Provider接线）。"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.auth import Argon2PasswordHasher, HmacGuestCredentialAdapter, JoseJwtAdapter
from app.adapters.dev_llm_stub import DevLLMStub
from app.adapters.openai_compatible_llm import LLMAuditRecord, OpenAICompatibleLLM
from app.agents.creative import ScriptCoauthorAgent, TrendAdvisorAgent
from app.api import install_error_handlers, router
from app.api.middleware import RequestBodyLimitMiddleware
from app.application.api import ApiFacade, ApiRuntime
from app.core.config import ScoringConfig, Settings
from app.db import models
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import (
    DomainError,
    LLMGeneration,
    Message,
    PrincipalType,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
)
from app.domain.ports import ClockPort
from app.repositories.api import ApiReadRepository
from app.repositories.cases import CaseRepository
from app.repositories.identity import IdentityRepository
from app.repositories.reviews import LexiconReviewRepository
from app.repositories.scoring import ScoringRepository
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository
from app.repositories.sessions import SessionRepository
from app.repositories.usage import UsageRepository
from app.services.auth import AdminUserService, AuthRateLimiter, AuthService
from app.services.case_management import CaseManagementService
from app.services.creative import CreativeService
from app.services.review import ReviewService
from app.services.scoring import PsychologyScorer
from app.services.sessions import SessionService
from app.services.usage import ServerQuotaPolicy, UsageMeter

_LOGGER = logging.getLogger(__name__)

# 后台分析/周词库没有用户预占，用SYSTEM主体记账；策略版本只用于审计分组，不含价格。
_SYSTEM_PRINCIPAL = UsagePrincipal(principal_type=PrincipalType.SYSTEM)
_SYSTEM_POLICY_VERSION = "system-llm-v1"
# model_calls.prompt_version 记录的是本适配器的提示与路由版本，便于回溯改参时间点。
_MODEL_CALL_PROMPT_VERSION = "openai-compatible-chat-v1"


class SystemClock:
    """为生产组合根提供带UTC时区的当前时间。"""

    def now(self) -> datetime:
        """返回当前UTC时间。"""
        return datetime.now(UTC)


class UnconfiguredFacade:
    """在认证密钥缺失时保持模块可导入并拒绝所有真实请求。"""

    def __getattr__(self, name: str) -> Any:
        """禁止未完成安全配置的应用伪造成功。"""
        del name
        raise DomainError("auth_configuration_invalid")


class _RecordingDevLLMStub:
    """在开发桩回执后补写 model_calls 审计行的组合根包装。

    为什么需要它：`chat_messages.model_call_id` 外键指向 `model_calls`，而仓库中
    只有LLM适配器会持久化这条审计（卡11测试fake同样如此）。卡16要求桩本身保持
    无数据库、无时钟（见 `DevLLMStub`），因此由组合根在调用前注入既有
    `ClockPort` 与真实工厂，写入 provider=dev_stub、0 token、0 成本的审计行。
    """

    def __init__(
        self,
        stub: DevLLMStub,
        factory: sessionmaker[Session],
        clock: SystemClock,
    ) -> None:
        """保存无DB的桩、会话工厂与组合根时钟。"""
        self._stub = stub
        self._factory = factory
        self._clock = clock

    def generate(self, messages: Sequence[Message], schema: type[Any], task_type: str) -> Any:
        """直接委托无副作用的桩；分析路径不写 model_calls。"""
        return self._stub.generate(messages, schema, task_type)

    def generate_metered(
        self,
        messages: Sequence[Message],
        schema: type[Any],
        task_type: str,
        request_id: str,
    ) -> LLMGeneration[Any]:
        """取得桩回执后按 request_id 关联预占事件并写入唯一审计行。"""
        generation = self._stub.generate_metered(messages, schema, task_type, request_id)
        attempt = generation.attempts[0]
        with self._factory.begin() as database:
            if database.get(models.ModelCall, attempt.model_call_id) is not None:
                return generation
            usage_event_id = database.scalar(
                text("SELECT id FROM usage_events WHERE request_id=:request_id LIMIT 1"),
                {"request_id": request_id},
            )
            if usage_event_id is None:
                raise DomainError("invalid_usage_input")
            database.add(
                models.ModelCall(
                    id=attempt.model_call_id,
                    task_type=task_type,
                    provider="dev_stub",
                    model="dev-stub",
                    prompt_version="dev-stub-v1",
                    input_hash=request_id,
                    input_tokens=attempt.input_tokens,
                    output_tokens=attempt.output_tokens,
                    cost_estimate=attempt.estimated_cost,
                    latency_ms=0,
                    status="SUCCESS",
                    created_at=self._clock.now(),
                    usage_event_id=usage_event_id,
                    attempt_no=1,
                )
            )
        return generation


def _derived_request_id(messages: Sequence[Message], task_type: str) -> str:
    """为没有幂等键的调用派生稳定请求号，保证同键重放不重复落审计行。

    用规范JSON做输入摘要：既稳定又不会把Prompt原文写进任何审计字段。
    """
    payload = [{"role": message.role.value, "content": message.content} for message in messages]
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{task_type}:{raw}".encode()).hexdigest()


class _AuditedOpenAICompatibleLLM:
    """把真实适配器的每次HTTP尝试写入 `model_calls` 并终决用量的组合根装饰器。

    为什么需要它：适配器不许依赖数据库，而 `chat_messages.model_call_id` 外键必须指向
    真实审计行（卡11/卡16同一约束）。已有USER/GUEST预占就关联原事件；分析、周词库等
    后台任务没有预占时，由本装饰器复用 `UsageRepository` 建立并结算SYSTEM事件。
    """

    def __init__(
        self,
        llm: OpenAICompatibleLLM,
        factory: sessionmaker[Session],
        clock: ClockPort,
        settings: Settings,
    ) -> None:
        """保存真实适配器、会话工厂、组合根时钟与业务时区配置。

        副作用：`generate_metered` 会写 `model_calls` 与 `usage_events`。
        """
        self._llm = llm
        self._factory = factory
        self._clock = clock
        self._usage = UsageRepository(factory)
        self._business_timezone = ZoneInfo(settings.quota_business_timezone)

    @property
    def last_audit(self) -> tuple[LLMAuditRecord, ...]:
        """透出最近一次调用的逐attempt脱敏审计记录，供测试与诊断。"""
        return self._llm.last_audit

    def generate(self, messages: Sequence[Message], schema: type[Any], task_type: str) -> Any:
        """无幂等键的旧入口：派生稳定请求号后仍走计量与审计链路。"""
        return self.generate_metered(
            messages, schema, task_type, _derived_request_id(messages, task_type)
        ).output

    def generate_metered(
        self,
        messages: Sequence[Message],
        schema: type[Any],
        task_type: str,
        request_id: str,
    ) -> LLMGeneration[Any]:
        """执行真实调用并按已知attempt落库；失败也保留已发送尝试。

        为什么失败也要落库：进入send之后的429、5xx、超时都可能计费，
        丢掉这些attempt就等于宣称零消耗（裁决§4.4）。
        """
        try:
            generation = self._llm.generate_metered(messages, schema, task_type, request_id)
        except DomainError:
            self._persist(request_id, task_type)
            raise
        self._persist(request_id, task_type)
        return generation

    def _persist(self, request_id: str, task_type: str) -> None:
        """逐attempt幂等写入 `model_calls`，并为自建SYSTEM事件结算用量。"""
        records = self._llm.last_audit
        if not records:
            # 发送前就失败的调用没有Provider attempt，不伪造审计行也不建SYSTEM事件。
            return
        usage_event_id, created = self._ensure_usage_event(request_id)
        with self._factory.begin() as database:
            for record in records:
                if database.get(models.ModelCall, record.model_call_id) is not None:
                    continue
                database.add(
                    models.ModelCall(
                        id=record.model_call_id,
                        task_type=task_type,
                        provider="openai_compatible",
                        model=record.model,
                        prompt_version=_MODEL_CALL_PROMPT_VERSION,
                        input_hash=record.input_hash,
                        input_tokens=record.input_tokens,
                        output_tokens=record.output_tokens,
                        cost_estimate=record.estimated_cost,
                        latency_ms=record.latency_ms,
                        status=record.status,
                        created_at=self._clock.now(),
                        usage_event_id=usage_event_id,
                        attempt_no=record.attempt_no,
                    )
                )
        if created:
            self._settle_system(request_id, records)

    def _ensure_usage_event(self, request_id: str) -> tuple[str, bool]:
        """复用同请求号的既有预占事件；没有时创建一个SYSTEM预占。

        Returns:
            `(usage_event_id, 是否由本装饰器新建)`；新建的事件由本装饰器负责结算。
        """
        with self._factory.begin() as database:
            existing = database.scalar(
                text("SELECT id FROM usage_events WHERE request_id=:request_id LIMIT 1"),
                {"request_id": request_id},
            )
        if existing is not None:
            return str(existing), False
        event = self._usage.reserve(
            UsageReservation(
                principal=_SYSTEM_PRINCIPAL,
                request_id=request_id,
                policy_version=_SYSTEM_POLICY_VERSION,
                reserved_tokens=0,
            )
        )
        return event.id, True

    def _settle_system(self, request_id: str, records: tuple[LLMAuditRecord, ...]) -> None:
        """按全部已知attempt汇总结算自建SYSTEM事件。

        为什么按记录求和而不是取最后一次：重试可能被重复计费，逐attempt求和才是诚实的上限口径。
        """
        event = self._usage.get_by_request_id(_SYSTEM_PRINCIPAL, request_id)
        if event is None:
            return
        business_date = event.created_at.astimezone(self._business_timezone).date().isoformat()
        self._usage.settle(
            UsageSettlement(
                principal=_SYSTEM_PRINCIPAL,
                request_id=request_id,
                business_date=business_date,
                input_tokens=sum(item.input_tokens for item in records),
                output_tokens=sum(item.output_tokens for item in records),
                estimated_cost=sum(item.estimated_cost for item in records),
            )
        )


def build_runtime(
    settings: Settings,
    *,
    database_url: str | None = None,
    clock: ClockPort | None = None,
) -> ApiRuntime:
    """按配置装配运行时；disabled不装创作链，dev_stub与真实Provider各自唯一接线。

    Args:
        settings: 已完成四闸或真实模式联合校验的配置。
        database_url: 显式SQLite URL；为空时按 ``data_path/cases.sqlite3`` 推导。
        clock: 可选UTC时钟；测试与seed可用同一固定时钟保证窗口对齐，默认系统时钟。

    Returns:
        含可信门面、允许来源与Cookie策略的运行时。

    Raises:
        DomainError: Settings 已抛出的非法组合（本函数不再二次降级）。
    """
    if settings.jwt_secret is None or settings.guest_device_hmac_secret is None:
        return ApiRuntime(
            facade=UnconfiguredFacade(),
            allowed_origins=settings.allowed_origins,
            cookie_secure=settings.cookie_secure,
        )
    resolved_url = database_url or (
        f"sqlite:///{(Path(settings.data_path) / 'cases.sqlite3').as_posix()}"
    )
    engine = create_db_engine(resolved_url)
    factory = create_session_factory(engine)
    active_clock = clock or SystemClock()
    identity_repository = IdentityRepository(factory)
    auth_service = AuthService(
        identity_repository,
        Argon2PasswordHasher(),
        JoseJwtAdapter(settings),
        HmacGuestCredentialAdapter(settings),
        active_clock,
        settings,
    )
    # 为什么：dev_stub与真实Provider都复用卡11的CreativeSessionRepository；生产disabled
    # 保持卡12的SessionRepository，两者只在“是否绑定评分运行”这一能力上有差异。
    use_dev_stub = settings.llm_provider == "dev_stub"
    use_real_provider = settings.llm_provider == "openai_compatible"
    use_creative = use_dev_stub or use_real_provider
    session_repository = (
        CreativeSessionRepository(factory, active_clock)
        if use_creative
        else SessionRepository(factory, active_clock)
    )
    script_repository = ScriptRepository(factory)
    session_service = SessionService(session_repository, script_repository)
    case_repository = CaseRepository(factory, active_clock)
    case_service = CaseManagementService(case_repository)
    review_service = ReviewService(LexiconReviewRepository(factory, active_clock), auth_service)
    creative: CreativeService | None = None
    if use_creative:
        usage_repository = UsageRepository(factory)
        if use_dev_stub:
            llm: Any = _RecordingDevLLMStub(DevLLMStub(), factory, active_clock)
            # 启用告警只写provider与固定开发目录，绝不回显任何密钥。
            _LOGGER.warning(
                "本地开发桩已启用：llm_provider=%s data_path=%s（仅限本地开发，禁止生产）",
                settings.llm_provider,
                settings.data_path,
            )
        else:
            llm = _AuditedOpenAICompatibleLLM(
                OpenAICompatibleLLM(settings), factory, active_clock, settings
            )
            # 真实模式告警只写provider、模型名与价格来源，绝不回显URL、密钥或任何原文。
            _LOGGER.warning(
                "真实OpenAI兼容Provider已启用：llm_provider=%s batch_model=%s"
                " creative_model=%s price_source=%s",
                settings.llm_provider,
                settings.batch_model,
                settings.creative_model,
                settings.llm_price_source,
            )
        creative = CreativeService(
            sessions=session_repository,
            scripts=script_repository,
            trend_agent=TrendAdvisorAgent(case_repository, llm),
            coauthor_agent=ScriptCoauthorAgent(llm),
            usage_meter=UsageMeter(
                policy=ServerQuotaPolicy(usage_repository, identity_repository),
                usage_repository=usage_repository,
                identity_repository=identity_repository,
                settings=settings,
                session_repository=session_repository,
            ),
            clock=active_clock,
            scorer=PsychologyScorer(ScoringRepository(factory), active_clock, ScoringConfig()),
            # 真实Provider在返回回执前失败时无法排除已发送与计费，必须保守结算而不是释放。
            conservative_failure_settlement=use_real_provider,
        )
    facade = ApiFacade(
        auth=auth_service,
        admin_users=AdminUserService(
            identity_repository,
            Argon2PasswordHasher(),
            auth_service,
            settings,
        ),
        reads=ApiReadRepository(factory),
        clock=active_clock,
        settings=settings,
        sessions=session_service,
        cases=case_service,
        reviews=review_service,
        scripts=script_repository,
        creative=creative,
    )
    return ApiRuntime(
        facade=facade,
        allowed_origins=settings.allowed_origins,
        cookie_secure=settings.cookie_secure,
    )


def _default_runtime() -> ApiRuntime:
    """从环境配置装配真实SQLite仓储与04至16公开服务。

    Raises:
        DomainError: 四闸非法组合；pydantic会把validator内的ValueError包成
            ValidationError，启动必须回落到冻结的 invalid_config_value。
    """
    try:
        settings = Settings()
    except ValidationError as error:
        raise DomainError("invalid_config_value") from error
    return build_runtime(settings)


def create_app(overrides: ApiRuntime | None = None) -> FastAPI:
    """创建状态隔离的FastAPI实例并安装冻结路由与错误处理。"""
    application = FastAPI(title="爆款心法 API", version="1.0.0")
    runtime = overrides or _default_runtime()
    application.state.api_runtime = runtime
    application.state.auth_rate_limiter = runtime.auth_rate_limiter or AuthRateLimiter()
    application.add_middleware(RequestBodyLimitMiddleware)
    install_error_handlers(application)
    application.include_router(router)
    return application


app = create_app()
