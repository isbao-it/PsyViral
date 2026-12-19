"""卡16开发桩LLM适配器：四冻结task/schema的确定性离线结构化输出。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.domain.entities import (
    AnalysisCategoryLabel,
    AnalysisConclusion,
    AnalysisTermLabel,
    DomainError,
    EvidenceRef,
    LLMAttempt,
    LLMGeneration,
    Message,
    MessageRole,
    StructuredCaseAnalysis,
    StructuredCreativeTurn,
    StructuredTrendCandidate,
    StructuredTrendRecommendation,
    WeeklyExtractionEvidence,
    WeeklyExtractionItem,
    WeeklyExtractionResponse,
)

TModel = TypeVar("TModel", bound=BaseModel)

# 所有可见输出统一前缀：开发桩绝不冒充真实模型质量（裁决§4）。
_MARK = "【开发桩】"

# 卡16冻结的四对task/schema；新增或改名必须同步改卡与测试。
_SUPPORTED: dict[str, type[BaseModel]] = {
    "CASE_ANALYSIS": StructuredCaseAnalysis,
    "TREND_ADVISOR": StructuredTrendRecommendation,
    "SCRIPT_COAUTHOR": StructuredCreativeTurn,
    "WEEKLY_LEXICON_EXTRACT": WeeklyExtractionResponse,
}


def _canonical_json(value: object) -> str:
    """生成确定性digest与解析共用的排序规范JSON。"""
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


class DevLLMStub:
    """只支持四个冻结task/schema的本地确定性LLM实现。

    设计约束（裁决§1/§5）：不联网、不读环境与密钥、不用随机数或系统时钟；
    输出只由输入消息、schema与task_type导出，`model_call_id`额外混入request_id。
    """

    def generate(
        self,
        messages: Sequence[Message],
        schema: type[TModel],
        task_type: str,
    ) -> TModel:
        """按冻结task模板返回传入schema实例。

        Args:
            messages: 必须是一个SYSTEM后跟唯一一个canonical JSON USER消息。
            schema: 调用方期望的Pydantic结构，必须与task_type精确配对。
            task_type: 四个冻结任务类型之一。

        Returns:
            通过与输入白名单约束一致的schema实例。

        Raises:
            DomainError: task/schema不配对、消息形状非法或载荷缺少白名单材料。
        """
        payload = self._parse(messages, schema, task_type)
        return self._render(task_type, payload, schema)

    def generate_metered(
        self,
        messages: Sequence[Message],
        schema: type[TModel],
        task_type: str,
        request_id: str,
    ) -> LLMGeneration[TModel]:
        """返回结构化结果和恰一条确定性零消耗本地attempt。

        Args:
            messages: 与generate相同的冻结消息形状。
            schema: 与task_type精确配对的Pydantic结构。
            task_type: 四个冻结任务类型之一。
            request_id: 进入digest的调用键；只影响call id，不影响输出。

        Returns:
            含一个本地已执行、可靠零消耗、不可重试attempt的回执。
        """
        digest = self._digest(messages, schema, task_type, request_id)
        payload = self._parse(messages, schema, task_type)
        output = self._render(task_type, payload, schema)
        attempt = LLMAttempt(
            model_call_id=f"dev-stub-{digest[:24]}",
            input_tokens=0,
            output_tokens=0,
            estimated_cost=0.0,
            provider_called=True,  # 本地桩确实执行了，只是不产生外部消耗。
            zero_consumption_proven=True,
            retryable=False,
            retry_after_seconds=None,
        )
        return LLMGeneration(output=output, attempts=(attempt,))

    def _digest(
        self,
        messages: Sequence[Message],
        schema: type[BaseModel],
        task_type: str,
        request_id: str,
    ) -> str:
        """对messages/schema/task_type/request_id四元组计算SHA-256。"""
        payload = {
            "messages": [
                {"role": message.role.value, "content": message.content} for message in messages
            ],
            "schema": f"{schema.__module__}.{schema.__qualname__}",
            "task_type": task_type,
            "request_id": request_id,
        }
        return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()

    def _parse(
        self,
        messages: Sequence[Message],
        schema: type[BaseModel],
        task_type: str,
    ) -> dict[str, Any]:
        """校验冻结任务对与消息形状并解析唯一USER JSON。"""
        expected = _SUPPORTED.get(task_type)
        if expected is None or expected is not schema:
            raise DomainError("invalid_analysis_payload")
        if len(messages) != 2:
            raise DomainError("invalid_analysis_payload")
        system, user = messages
        if system.role is not MessageRole.SYSTEM or user.role is not MessageRole.USER:
            raise DomainError("invalid_analysis_payload")
        try:
            payload = json.loads(user.content)
        except (TypeError, ValueError) as error:
            raise DomainError("invalid_analysis_payload") from error
        if not isinstance(payload, dict):
            raise DomainError("invalid_analysis_payload")
        return payload

    def _render(
        self,
        task_type: str,
        payload: dict[str, Any],
        schema: type[TModel],
    ) -> TModel:
        """按task分派固定模板，并把schema校验失败收敛为既有领域错误。"""
        builders = {
            "CASE_ANALYSIS": _render_case_analysis,
            "TREND_ADVISOR": _render_trend,
            "SCRIPT_COAUTHOR": _render_creative,
            "WEEKLY_LEXICON_EXTRACT": _render_lexicon,
        }
        try:
            output = builders[task_type](payload)
        except DomainError:
            raise
        except (KeyError, TypeError, ValueError, ValidationError) as error:
            raise DomainError("invalid_analysis_payload") from error
        if not isinstance(output, schema):
            raise DomainError("invalid_analysis_payload")
        return output


def _evidence_ref(source: dict[str, Any]) -> EvidenceRef:
    """从输入source导出只含定位、不复制原文的证据引用。"""
    return EvidenceRef(
        kind=source["kind"],
        source_id=source["source_id"],
        field=source["field"],
    )


def _render_case_analysis(payload: dict[str, Any]) -> StructuredCaseAnalysis:
    """只引用输入source、active分类和正式词的分析输出。"""
    sources = [
        source
        for source in payload.get("sources", [])
        if isinstance(source, dict) and str(source.get("value", "")).strip()
    ]
    if not sources:
        raise DomainError("invalid_analysis_evidence")
    evidence = (_evidence_ref(sources[0]),)
    categories = tuple(
        AnalysisCategoryLabel(category_id=item["category_id"], confidence=0.5, evidence=evidence)
        for item in payload.get("active_categories", [])[:3]
    )
    terms = tuple(
        AnalysisTermLabel(term_id=item["term_id"], confidence=0.5, evidence=evidence)
        for item in payload.get("active_terms", [])[:3]
    )
    return StructuredCaseAnalysis(
        summary=f"{_MARK}根据{len(sources)}条输入证据给出离线分析摘要。",
        conclusions=(
            AnalysisConclusion(
                text=f"{_MARK}案例存在可回指输入证据的情绪与冲突线。",
                confidence=0.5,
                evidence=evidence,
            ),
        ),
        categories=categories,
        term_labels=terms,
    )


def _render_trend(payload: dict[str, Any]) -> StructuredTrendRecommendation:
    """最多取前三分类，每类只引用输入证据ID。"""
    categories = [item for item in payload.get("categories", []) if isinstance(item, dict)]
    selected: list[StructuredTrendCandidate] = []
    for item in categories[:3]:
        case_ids = [
            evidence["case_id"]
            for evidence in item.get("evidence_cases", [])
            if isinstance(evidence, dict) and evidence.get("case_id")
        ]
        if not case_ids:
            raise DomainError("invalid_analysis_evidence")
        selected.append(
            StructuredTrendCandidate(
                category_id=item["category_id"],
                category_name=item["category_name"],
                evidence_case_ids=(case_ids[0],),
                fit_reason=f"{_MARK}与输入方向保持一致，只依据给定证据。",
            )
        )
    if not selected:
        raise DomainError("invalid_analysis_payload")
    lines = [f"{_MARK}方向稿"]
    for index, item in enumerate(selected, start=1):
        lines.append(f"{index}. 分类：{item.category_name}（{item.category_id}）")
        lines.append(f"   证据案例：{'、'.join(item.evidence_case_ids)}")
    lines.append(f"{_MARK}以上内容为本地开发桩，请据此继续创作。")
    return StructuredTrendRecommendation(
        assistant_text=f"{_MARK}共选出{len(selected)}个可用的开发分类。",
        direction_draft="\n".join(lines),
        candidates=tuple(selected),
    )


def _render_creative(payload: dict[str, Any]) -> StructuredCreativeTurn:
    """保留当前稿并追加一段含输入Top-3词的多行人话。"""
    current = payload.get("current_script") or {}
    content = str(current.get("content", "")) if isinstance(current, dict) else ""
    top_items = [item for item in payload.get("top_items", []) if isinstance(item, dict)][:3]
    term_ids = tuple(str(item["term_id"]) for item in top_items)
    names = tuple(str(item.get("canonical_name") or item["term_id"]) for item in top_items)
    evidence_ids: list[str] = []
    for item in top_items:
        evidence = item.get("evidence") or {}
        for case in evidence.get("support_cases", []) if isinstance(evidence, dict) else []:
            case_id = case.get("case_id") if isinstance(case, dict) else None
            if case_id and case_id not in evidence_ids:
                evidence_ids.append(case_id)
    if not term_ids:
        raise DomainError("invalid_analysis_payload")
    if not evidence_ids:
        raise DomainError("invalid_analysis_evidence")
    paragraph = (
        f"{_MARK}新增段落：把{'、'.join(names)}三处心理落差写成三段可拍的短句，"
        "第一段先示弱，第二段给冲突，第三段用一句反转收住，全部保持口语化。"
    )
    complete_script = f"{content}\n\n{paragraph}" if content else paragraph
    return StructuredCreativeTurn(
        assistant_text=f"{_MARK}已保留当前稿，并在结尾新增一段包含三个心理词的人话。",
        complete_script=complete_script,
        used_term_ids=term_ids,
        evidence_case_ids=tuple(evidence_ids),
    )


def _render_lexicon(payload: dict[str, Any]) -> WeeklyExtractionResponse:
    """表面词可读，证据定位只取输入sources。"""
    evidence = tuple(
        WeeklyExtractionEvidence(
            source_type=source["source_type"],
            source_id=source["source_id"],
            field=source["field"],
        )
        for source in payload.get("sources", [])
        if isinstance(source, dict)
        and source.get("source_type")
        and source.get("source_id")
        and source.get("field")
    )
    if not evidence:
        raise DomainError("invalid_analysis_evidence")
    return WeeklyExtractionResponse(
        items=(
            WeeklyExtractionItem(
                surface_form=f"{_MARK}共情",
                count=1,
                confidence=0.5,
                evidence=(evidence[0],),
            ),
        )
    )
