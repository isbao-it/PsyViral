"""卡17通用OpenAI兼容真实LLM适配器：四任务路由、结构fail-closed、重试与诚实计量。

设计要点（裁决§4）：一个实现服务DeepSeek/OpenAI/GLM/本地兼容端点，厂商差异全部走配置；
只调用 `POST {base_url}/chat/completions`；每次真实HTTP尝试单独出回执，绝不覆盖前一次；
token只信provider usage，缺失时数值记0但明确标为“未知、非零消耗证明”。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.core.config import Settings
from app.domain.entities import (
    DomainError,
    LLMAttempt,
    LLMGeneration,
    Message,
    MessageRole,
    StructuredCaseAnalysis,
    StructuredCreativeTurn,
    StructuredTrendRecommendation,
    WeeklyExtractionResponse,
)

TModel = TypeVar("TModel", bound=BaseModel)

# 连接与池等待上限：卡17裁决§4.3固定5秒；读写等待用配置的llm_timeout_seconds。
_CONNECT_TIMEOUT_SECONDS = 5.0
# 无有效Retry-After头时的唯一一次短退避：裁决§4.3。
_DEFAULT_BACKOFF_SECONDS = 1.0
# Retry-After只接受“不超过8秒的非负整数秒”，其余记录后直接失败：裁决§4.3。
_MAX_RETRY_AFTER_SECONDS = 8
# 格式修复时回显的原答长度上限：只回显有限长度，避免把整段生成重新计费。
_REPAIR_ECHO_LIMIT = 2000
# 每百万token成本分母；改它会让所有历史成本口径失真。
_COST_DENOMINATOR = 1_000_000

# 可自动重试的上游状态；401/403/404/409/422及其他4xx不重试（裁决§4.3）。
_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
# 连接类失败可占第二次机会；读写超时与协议中断因请求可能已被处理只报告不重发。
_RETRYABLE_TRANSPORT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
_AMBIGUOUS_TRANSPORT = (httpx.ReadTimeout, httpx.WriteTimeout, httpx.RemoteProtocolError)

_ROLE_NAMES = {
    MessageRole.SYSTEM: "system",
    MessageRole.USER: "user",
    MessageRole.ASSISTANT: "assistant",
}

_JSON_INSTRUCTION = (
    "只输出一个JSON对象，不要Markdown代码块、不要解释文字、不要省略字段；"
    "必须严格满足以下JSON Schema：\n{schema}"
)
_REPAIR_INSTRUCTION = (
    "上一条回复不是合法的单个JSON对象（校验摘要：{summary}）。"
    "只返回修正后的一个JSON对象，不要解释、不要Markdown代码块。"
)
_REPAIR_PREFIX = "invalid_json"  # json.loads失败时的校验摘要，不含任何输入值。


@dataclass(frozen=True, slots=True)
class _TaskProfile:
    """一个冻结task的路由参数；模型名仍由配置提供，不写死厂商。"""

    schema: type[BaseModel]
    model_slot: str
    temperature: float
    max_tokens: int


# 四任务冻结路由表（裁决§4.7）；未知task或错配schema在发送前拒绝。
_TASK_PROFILES: dict[str, _TaskProfile] = {
    "CASE_ANALYSIS": _TaskProfile(StructuredCaseAnalysis, "batch_model", 0.1, 2048),
    "WEEKLY_LEXICON_EXTRACT": _TaskProfile(WeeklyExtractionResponse, "batch_model", 0.0, 2048),
    "TREND_ADVISOR": _TaskProfile(StructuredTrendRecommendation, "creative_model", 0.4, 3072),
    "SCRIPT_COAUTHOR": _TaskProfile(StructuredCreativeTurn, "creative_model", 0.7, 4096),
}


@dataclass(frozen=True, slots=True)
class LLMAuditRecord:
    """一次真实HTTP尝试的脱敏审计元数据，供组合根逐attempt写入 `model_calls`。

    为什么单独存在：冻结端口 `generate_metered` 只返回 `LLMAttempt`（八字段、无状态与耗时），
    而审计表还需要task/model/attempt号/状态/耗时/FK。这里只承载脱敏事实，
    不含密钥、Prompt与响应原文。
    """

    model_call_id: str
    attempt_no: int
    task_type: str
    model: str
    temperature: float
    max_tokens: int
    input_hash: str
    input_tokens: int
    output_tokens: int
    estimated_cost: float
    latency_ms: int
    status: str
    provider_called: bool
    zero_consumption_proven: bool
    retryable: bool
    retry_after_seconds: float | None


def _profile_for(task_type: str, schema: type[BaseModel]) -> _TaskProfile:
    """按冻结路由表校验task与schema精确配对，错配即发送前拒绝。"""
    profile = _TASK_PROFILES.get(task_type)
    if profile is None or profile.schema is not schema:
        raise DomainError("invalid_analysis_payload")
    return profile


def _valid_token(value: object) -> bool:
    """只接受真正的非负整数token；布尔与浮点在JSON里也是结构无效。"""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _usage_of(payload: Mapping[str, Any]) -> tuple[int, int] | None:
    """读取完整且非负的usage；半缺、负数、布尔一律视为结构无效。

    Returns:
        `(prompt_tokens, completion_tokens)`；结构无效返回None，由调用方记为“未知”。
    """
    usage = payload.get("usage")
    if not isinstance(usage, Mapping):
        return None
    prompt_tokens = usage.get("prompt_tokens")
    completion_tokens = usage.get("completion_tokens")
    if not _valid_token(prompt_tokens) or not _valid_token(completion_tokens):
        return None
    return int(prompt_tokens), int(completion_tokens)


def _content_of(payload: Mapping[str, Any]) -> str | None:
    """按兼容字段取 `choices[0].message.content`；结构不符返回None。"""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    message = choices[0].get("message") if isinstance(choices[0], Mapping) else None
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    return content if isinstance(content, str) else None


def _call_id(task_type: str, request_id: str, attempt_no: int) -> str:
    """由task/请求键/attempt号派生稳定且互不相同的call id。

    为什么不用provider返回的id：同一provider响应id可能被重放，而每次真实HTTP尝试
    都可能计费，必须按请求与attempt隔离，不能被供应商id合并。
    """
    raw = f"{task_type}:{request_id}:{attempt_no}".encode()
    return f"llm-{hashlib.sha256(raw).hexdigest()[:24]}"


def _request_id_header(task_type: str, request_id: str) -> str:
    """生成同一逻辑请求稳定的关联ID；只用于关联，不宣称厂商幂等。"""
    raw = f"{task_type}:{request_id}".encode()
    return hashlib.sha256(raw).hexdigest()[:32]


def _validation_summary(error: ValidationError) -> str:
    """把Pydantic错误压成只含字段路径与错误类型的短摘要，绝不带输入值。"""
    parts: list[str] = []
    for item in error.errors()[:8]:
        location = ".".join(str(piece) for piece in item["loc"]) or "<root>"
        parts.append(f"{location}:{item['type']}")
    return ",".join(parts)


def _retry_after(response: httpx.Response) -> tuple[float | None, bool]:
    """解析Retry-After，返回(可诊断秒数, 是否允许本次重发)。

    为什么非法头不重发：头存在但不可用时无法确定上游何时恢复，等待无依据；
    保守失败比按猜测退避重复计费更安全（裁决§4.3“否则记录并失败”）。
    """
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None, True
    text = raw.strip()
    if text.isdigit():
        seconds = int(text)
        if seconds <= _MAX_RETRY_AFTER_SECONDS:
            return float(seconds), True
        return float(seconds), False
    return None, False


class OpenAICompatibleLLM:
    """用单一OpenAI兼容链路服务四个冻结task/schema的真实LLM实现。"""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleeper: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        """保存配置并建立禁重定向、禁环境代理、不可关闭TLS校验的HTTP客户端。

        Args:
            settings: 已通过真实Provider非法配置校验的配置。
            transport: 测试注入的MockTransport；为空时使用真实网络传输。
            sleeper: 退避等待函数；测试注入假sleeper，避免真实墙钟等待。
            monotonic: 单调时钟；默认time.perf_counter，仅用于审计latency_ms。

        副作用：调用端口时会向配置origin发起HTTPS请求；自动测试一律注入MockTransport。
        """
        self._settings = settings
        self._sleeper = sleeper or time.sleep
        self._monotonic = monotonic or time.perf_counter
        timeout = float(settings.llm_timeout_seconds)
        self._client = httpx.Client(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(
                connect=_CONNECT_TIMEOUT_SECONDS,
                read=timeout,
                write=timeout,
                pool=_CONNECT_TIMEOUT_SECONDS,
            ),
        )
        self._audit: list[LLMAuditRecord] = []
        self._attempts: list[LLMAttempt] = []

    @property
    def last_audit(self) -> tuple[LLMAuditRecord, ...]:
        """返回最近一次逻辑请求的逐attempt脱敏审计记录。

        为什么保留失败记录：终态失败也要在 `model_calls` 留下已知attempt，
        否则已发出的请求会被当成“零消耗”。
        """
        return tuple(self._audit)

    def generate(
        self,
        messages: Sequence[Message],
        schema: type[TModel],
        task_type: str,
    ) -> TModel:
        """按传入schema返回结构化结果（不暴露attempt回执的分析路径旧入口）。"""
        return self._execute(messages, schema, task_type, "")

    def generate_metered(
        self,
        messages: Sequence[Message],
        schema: type[TModel],
        task_type: str,
        request_id: str,
    ) -> LLMGeneration[TModel]:
        """返回结构化结果与本次请求全部真实attempt回执。"""
        output = self._execute(messages, schema, task_type, request_id)
        return LLMGeneration(output=output, attempts=tuple(self._attempts))

    def _execute(
        self,
        messages: Sequence[Message],
        schema: type[TModel],
        task_type: str,
        request_id: str,
    ) -> TModel:
        """执行一次逻辑请求：最多两次真实调用，第二次只用于传输重试或格式修复。"""
        self._audit = []
        self._attempts = []
        profile = _profile_for(task_type, schema)
        model = self._model_name(profile)
        url = self._endpoint()
        headers = self._headers(task_type, request_id)
        wire = self._wire_messages(messages, schema)
        second_chance = True
        attempt_no = 1
        while True:
            body = self._body(wire, profile, model, task_type)
            started = self._monotonic()
            try:
                response = self._client.post(url, headers=headers, json=body)
            except httpx.HTTPError as error:
                latency = self._latency(started)
                retryable, resend, retry_after = _transport_failure(error)
                self._record(
                    attempt_no,
                    profile,
                    task_type,
                    request_id,
                    model,
                    None,
                    latency,
                    retryable,
                    retry_after,
                    "FAILED",
                )
                if retryable and resend and second_chance:
                    second_chance = False
                    self._sleeper(_DEFAULT_BACKOFF_SECONDS)
                    attempt_no += 1
                    continue
                raise DomainError("analysis_generation_failed") from error

            latency = self._latency(started)
            if response.status_code != 200:
                retryable, retry_after, can_retry = _status_failure(response)
                self._record(
                    attempt_no,
                    profile,
                    task_type,
                    request_id,
                    model,
                    None,
                    latency,
                    retryable,
                    retry_after,
                    "FAILED",
                )
                if retryable and can_retry and second_chance:
                    second_chance = False
                    self._sleeper(
                        retry_after if retry_after is not None else _DEFAULT_BACKOFF_SECONDS
                    )
                    attempt_no += 1
                    continue
                raise DomainError("analysis_generation_failed")

            payload = self._json_object(response)
            content = None if payload is None else _content_of(payload)
            if content is None:
                # 200但响应体不是兼容结构：按可重试传输失败处理，同样只占一次机会。
                self._record(
                    attempt_no,
                    profile,
                    task_type,
                    request_id,
                    model,
                    None,
                    latency,
                    True,
                    _DEFAULT_BACKOFF_SECONDS,
                    "FAILED",
                )
                if second_chance:
                    second_chance = False
                    self._sleeper(_DEFAULT_BACKOFF_SECONDS)
                    attempt_no += 1
                    continue
                raise DomainError("analysis_generation_failed")

            usage = _usage_of(payload)
            output, summary = self._parse(content, schema)
            if output is not None:
                status = "SUCCESS" if usage is not None else "SUCCESS_USAGE_UNKNOWN"
                self._record(
                    attempt_no,
                    profile,
                    task_type,
                    request_id,
                    model,
                    usage,
                    latency,
                    False,
                    None,
                    status,
                )
                return output

            self._record(
                attempt_no,
                profile,
                task_type,
                request_id,
                model,
                usage,
                latency,
                False,
                None,
                "FAILED",
            )
            if second_chance:
                # 第二次机会只用于一次格式修复：带限长原答与不含输入值的字段路径摘要。
                second_chance = False
                wire = self._repair_messages(messages, schema, content, summary)
                attempt_no += 1
                continue
            raise DomainError("invalid_analysis_payload")

    def _model_name(self, profile: _TaskProfile) -> str:
        """取配置里的模型名；空模型属于调用方载荷错误，必须在发送前拒绝。"""
        model = getattr(self._settings, profile.model_slot)
        if not isinstance(model, str) or not model.strip():
            raise DomainError("invalid_analysis_payload")
        return model

    def _endpoint(self) -> str:
        """只追加一个 `/chat/completions`，不做任何厂商路径猜测。"""
        base_url = self._settings.llm_base_url
        if base_url is None or not base_url.strip():
            raise DomainError("invalid_config_value")
        return f"{base_url.rstrip('/')}/chat/completions"

    def _headers(self, task_type: str, request_id: str) -> dict[str, str]:
        """构造请求头；密钥只在最小作用域解包成Authorization。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-Request-ID": _request_id_header(task_type, request_id),
        }
        secret = self._selected_secret()
        if secret is not None:
            headers["Authorization"] = f"Bearer {secret.get_secret_value()}"
        return headers

    def _selected_secret(self) -> SecretStr | None:
        """只解包 `llm_api_key_source` 选中的那一把密钥，绝不猜测或回退其他key。"""
        source = self._settings.llm_api_key_source
        if source == "none":
            return None
        candidates: dict[str, SecretStr | None] = {
            "generic": self._settings.llm_api_key,
            "openai": self._settings.openai_api_key,
            "deepseek": self._settings.deepseek_api_key,
            "glm": self._settings.glm_api_key,
        }
        return candidates[source]

    def _wire_messages(
        self, messages: Sequence[Message], schema: type[BaseModel]
    ) -> list[dict[str, str]]:
        """把领域消息映射成兼容消息，并把schema注入首条消息的指令区。

        为什么注入而不是新增消息：既保持调用方消息的次序与内容一字不丢，
        又让两档结构化模式都要求“只返回一个JSON对象”。
        """
        if not messages:
            raise DomainError("invalid_analysis_payload")
        schema_text = json.dumps(schema.model_json_schema(), ensure_ascii=False, sort_keys=True)
        wire: list[dict[str, str]] = []
        for index, message in enumerate(messages):
            content = message.content
            if index == 0:
                content = f"{content}\n\n{_JSON_INSTRUCTION.format(schema=schema_text)}"
            wire.append({"role": _ROLE_NAMES[message.role], "content": content})
        return wire

    def _repair_messages(
        self,
        messages: Sequence[Message],
        schema: type[BaseModel],
        content: str,
        summary: str,
    ) -> list[dict[str, str]]:
        """构造只含限长原答和字段路径摘要的修复消息，不夹带任何输入值。"""
        wire = self._wire_messages(messages, schema)
        wire.append({"role": "assistant", "content": content[:_REPAIR_ECHO_LIMIT]})
        wire.append({"role": "user", "content": _REPAIR_INSTRUCTION.format(summary=summary)})
        return wire

    def _body(
        self, wire: list[dict[str, str]], profile: _TaskProfile, model: str, task_type: str
    ) -> dict[str, Any]:
        """构造兼容请求体；仅json_schema档发送response_format，绝不自动降级。"""
        body: dict[str, Any] = {
            "model": model,
            "messages": wire,
            "temperature": profile.temperature,
            "max_tokens": profile.max_tokens,
        }
        if self._settings.llm_structured_output_mode == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": task_type.lower(),
                    "schema": profile.schema.model_json_schema(),
                    "strict": True,
                },
            }
        return body

    def _json_object(self, response: httpx.Response) -> Mapping[str, Any] | None:
        """把200响应体解析成JSON对象；解析失败只返回None，不截取片段。"""
        try:
            payload = response.json()
        except ValueError:
            return None
        return payload if isinstance(payload, Mapping) else None

    def _parse(self, content: str, schema: type[TModel]) -> tuple[TModel | None, str]:
        """只做完整 `json.loads` 加Pydantic校验，失败时返回稳定摘要。"""
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            return None, _REPAIR_PREFIX
        if not isinstance(payload, Mapping):
            return None, "not_json_object"
        try:
            return schema.model_validate(payload), ""
        except ValidationError as error:
            return None, _validation_summary(error)

    def _cost(self, usage: tuple[int, int] | None) -> float:
        """按显式配置的每百万token费率计算成本；usage未知时成本同样记0。"""
        if usage is None:
            return 0.0
        input_rate = float(self._settings.llm_input_price_per_million or 0.0)
        output_rate = float(self._settings.llm_output_price_per_million or 0.0)
        return (usage[0] * input_rate + usage[1] * output_rate) / _COST_DENOMINATOR

    def _latency(self, started: float) -> int:
        """返回本次尝试的整数毫秒耗时。"""
        return max(0, int((self._monotonic() - started) * 1000))

    def _record(
        self,
        attempt_no: int,
        profile: _TaskProfile,
        task_type: str,
        request_id: str,
        model: str,
        usage: tuple[int, int] | None,
        latency_ms: int,
        retryable: bool,
        retry_after: float | None,
        status: str,
    ) -> None:
        """为一次真实HTTP尝试追加attempt与审计记录，绝不覆盖前一次。

        不变量：只要进入send，`provider_called`恒为真、`zero_consumption_proven`恒为假——
        连接失败、429、5xx、超时或usage缺失都不能证明零消耗（裁决§4.4）。
        """
        input_tokens, output_tokens = usage or (0, 0)
        cost = self._cost(usage)
        call_id = _call_id(task_type, request_id, attempt_no)
        self._attempts.append(
            LLMAttempt(
                model_call_id=call_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=cost,
                provider_called=True,
                zero_consumption_proven=False,
                retryable=retryable,
                retry_after_seconds=retry_after,
            )
        )
        self._audit.append(
            LLMAuditRecord(
                model_call_id=call_id,
                attempt_no=attempt_no,
                task_type=task_type,
                model=model,
                temperature=profile.temperature,
                max_tokens=profile.max_tokens,
                input_hash=hashlib.sha256(f"{task_type}:{request_id}".encode()).hexdigest(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=cost,
                latency_ms=latency_ms,
                status=status,
                provider_called=True,
                zero_consumption_proven=False,
                retryable=retryable,
                retry_after_seconds=retry_after,
            )
        )


def _status_failure(response: httpx.Response) -> tuple[bool, float | None, bool]:
    """分类非200状态，返回(可重试, Retry-After诊断值, 本次是否允许重发)。"""
    if response.status_code not in _RETRYABLE_STATUSES:
        return False, None, False
    retry_after, allowed = _retry_after(response)
    return True, retry_after, allowed


def _transport_failure(error: Exception) -> tuple[bool, bool, float | None]:
    """分类传输异常，返回(可重试, 本次是否允许重发, 确定退避秒数)。"""
    if isinstance(error, _RETRYABLE_TRANSPORT):
        return True, True, _DEFAULT_BACKOFF_SECONDS
    if isinstance(error, _AMBIGUOUS_TRANSPORT):
        # 请求可能已被上游处理并计费，因此只报告可重试，不在本次自动重发。
        return True, False, None
    return False, False, None
