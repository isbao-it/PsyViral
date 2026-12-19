"""卡16开发桩适配器：四task双端口、领域白名单与确定性离线验收。"""

from __future__ import annotations

import ast
import inspect
import json
import socket
from pathlib import Path
from typing import Any

import pytest

from app.adapters.dev_llm_stub import DevLLMStub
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

_TASKS = (
    "CASE_ANALYSIS",
    "TREND_ADVISOR",
    "SCRIPT_COAUTHOR",
    "WEEKLY_LEXICON_EXTRACT",
)

_SCHEMAS: dict[str, type] = {
    "CASE_ANALYSIS": StructuredCaseAnalysis,
    "TREND_ADVISOR": StructuredTrendRecommendation,
    "SCRIPT_COAUTHOR": StructuredCreativeTurn,
    "WEEKLY_LEXICON_EXTRACT": WeeklyExtractionResponse,
}


def canonical(value: object) -> str:
    """生成与桩内部一致的排序规范JSON。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def analysis_payload() -> dict[str, Any]:
    """构造只含真实候选与可回指证据的案例分析载荷。"""
    return {
        "schema_version": "case-analysis-input-v1",
        "case_id": "case-1",
        "revision": 1,
        "sources": [
            {
                "kind": "TRANSCRIPT_SEGMENT",
                "source_id": "seg-1",
                "field": "text",
                "value": "主角先示弱再反转，情绪落差很大。",
                "content_origin": "UNTRUSTED_EXTERNAL",
                "sanitization_version": "external-text-nfkc-v1",
            }
        ],
        "active_terms": [{"term_id": "term-1", "canonical_name": "共情", "definition": "情绪共鸣"}],
        "active_categories": [{"category_id": "cat-1", "name": "反转", "definition": "意料之外"}],
        "prompt_version": "case-analysis-prompt-v1",
        "model_version": "structured-analysis-v1",
    }


def _trend_case(case_id: str, category_id: str) -> dict[str, Any]:
    """构造一条带真实分析回指的开发桩热点证据。"""
    return {
        "case_id": case_id,
        "analysis_id": f"analysis-{case_id}",
        "case_revision": 1,
        "category_id": category_id,
        "category_confidence": 0.9,
        "platform": "dev_stub",
        "title": f"【开发数据】{case_id}",
        "collected_at": "2026-09-17T00:00:00Z",
        "views": 100,
        "likes": 10,
    }


def trend_payload() -> dict[str, Any]:
    """构造三个分类、每类至少一条证据的热点载荷。"""
    return {
        "schema_version": "trend-recommendation-input-v1",
        "session_id": "s1",
        "script_id": "script1",
        "editor_version_id": "v1",
        "user_direction": {"content": "职场反转", "content_origin": "UNTRUSTED_USER"},
        "categories": [
            {
                "category_id": f"cat-{index}",
                "category_name": f"分类{index}",
                "case_count": 1,
                "views_sum": 100,
                "likes_sum": 10,
                "latest_collected_at": "2026-09-17T00:00:00Z",
                "evidence_cases": [_trend_case(f"case-{index}", f"cat-{index}")],
            }
            for index in (1, 2, 3)
        ],
        "prompt_version": "trend-advisor-prompt-v1",
        "model_version": "structured-creative-v1",
    }


def coauthor_payload() -> dict[str, Any]:
    """构造固定Top-3与真实支持案例的共创载荷。"""
    return {
        "schema_version": "creative-turn-input-v1",
        "session_id": "s1",
        "script_id": "script1",
        "current_version_id": "v1",
        "last_ai_version_id": None,
        "current_script": {
            "content": "第一行当前稿\n第二行当前稿",
            "content_origin": "UNTRUSTED_USER",
            "truncated": False,
        },
        "detected_user_edits": {},
        "confirmed_direction": {"category_id": "cat-1"},
        "scoring_run_id": "score-1",
        "top_items": [
            {
                "term_id": f"term-{index}",
                "canonical_name": f"词{index}",
                "rank": index,
                "evidence": {
                    "support_cases": [
                        {
                            "case_id": f"support-{index}",
                            "intersection_count": 0,
                            "union_count": 1,
                            "similarity": 0.0,
                            "case_text_hash": "h",
                        }
                    ]
                },
            }
            for index in (1, 2, 3)
        ],
        "recent_messages": [],
        "prompt_version": "script-coauthor-prompt-v1",
        "model_version": "structured-creative-v1",
    }


def lexicon_payload() -> dict[str, Any]:
    """构造只含证据定位的周词提取载荷。"""
    return {
        "case_id": "case-1",
        "sources": [
            {
                "source_type": "TRANSCRIPT",
                "source_id": "seg-1",
                "field": "text",
                "value": "RAW_SENTINEL",
            }
        ],
    }


def payload_for(task_type: str) -> dict[str, Any]:
    """按task返回对应载荷。"""
    return {
        "CASE_ANALYSIS": analysis_payload,
        "TREND_ADVISOR": trend_payload,
        "SCRIPT_COAUTHOR": coauthor_payload,
        "WEEKLY_LEXICON_EXTRACT": lexicon_payload,
    }[task_type]()


def user_message(payload: object) -> Message:
    """把载荷打包为唯一USER消息。"""
    return Message(role=MessageRole.USER, content=canonical(payload))


def call_messages(task_type: str, payload: object | None = None) -> tuple[Message, ...]:
    """返回一个SYSTEM加一个USER的冻结消息形状。"""
    values = payload_for(task_type) if payload is None else payload
    return (
        Message(role=MessageRole.SYSTEM, content=f"{task_type} system"),
        user_message(values),
    )


def _visible_text(task_type: str, output: Any) -> str:
    """抽取每种task的可见文案用于标记断言。"""
    if task_type == "TREND_ADVISOR":
        return output.assistant_text + output.direction_draft
    if task_type == "SCRIPT_COAUTHOR":
        return output.assistant_text + output.complete_script
    if task_type == "CASE_ANALYSIS":
        return output.summary + "".join(item.text for item in output.conclusions)
    return "".join(item.surface_form for item in output.items)


@pytest.mark.parametrize("task_type", _TASKS)
def test_16_bg02_generate_supports_exact_four_task_schema_pairs(task_type: str) -> None:
    """四个task/schema对都能返回传入schema实例并带开发桩标记。"""
    output = DevLLMStub().generate(call_messages(task_type), _SCHEMAS[task_type], task_type)

    assert isinstance(output, _SCHEMAS[task_type])
    assert "【开发桩】" in _visible_text(task_type, output)


@pytest.mark.parametrize("task_type", _TASKS)
def test_16_bg02_generate_metered_wraps_one_deterministic_local_attempt(
    task_type: str,
) -> None:
    """generate_metered恰返回一条确定性零消耗本地attempt。"""
    messages = call_messages(task_type)
    generation = DevLLMStub().generate_metered(
        messages, _SCHEMAS[task_type], task_type, "request-1"
    )

    assert isinstance(generation, LLMGeneration)
    assert len(generation.attempts) == 1
    attempt = generation.attempts[0]
    assert isinstance(attempt, LLMAttempt)
    assert attempt.model_call_id.startswith("dev-stub-")
    assert len(attempt.model_call_id) == len("dev-stub-") + 24
    assert (attempt.input_tokens, attempt.output_tokens, attempt.estimated_cost) == (0, 0, 0.0)
    assert attempt.provider_called is True
    assert attempt.zero_consumption_proven is True
    assert attempt.retryable is False
    assert attempt.retry_after_seconds is None


def test_16_bg02_unknown_task_or_schema_mismatch_fails_closed() -> None:
    """未知task、同task错schema、缺/多USER消息与坏JSON都拒绝。"""
    stub = DevLLMStub()
    messages = call_messages("CASE_ANALYSIS")

    with pytest.raises(DomainError):
        stub.generate(messages, StructuredCaseAnalysis, "UNKNOWN_TASK")
    with pytest.raises(DomainError):
        stub.generate(messages, StructuredTrendRecommendation, "CASE_ANALYSIS")
    with pytest.raises(DomainError):
        stub.generate(messages[:1], StructuredCaseAnalysis, "CASE_ANALYSIS")
    with pytest.raises(DomainError):
        stub.generate(
            (*messages, Message(role=MessageRole.USER, content="{}")),
            StructuredCaseAnalysis,
            "CASE_ANALYSIS",
        )
    with pytest.raises(DomainError):
        stub.generate(
            (
                Message(role=MessageRole.SYSTEM, content="sys"),
                Message(role=MessageRole.USER, content="not-json"),
            ),
            StructuredCaseAnalysis,
            "CASE_ANALYSIS",
        )


def test_16_bg03_trend_and_coauthor_only_reuse_input_ids_and_top3_order() -> None:
    """热点只引用输入分类/案例，共创严格回显输入Top-3顺序。"""
    stub = DevLLMStub()
    trend = stub.generate(
        call_messages("TREND_ADVISOR"),
        StructuredTrendRecommendation,
        "TREND_ADVISOR",
    )
    assert len(trend.candidates) == 3
    for index, candidate in enumerate(trend.candidates, start=1):
        assert candidate.category_id == f"cat-{index}"
        assert candidate.category_name == f"分类{index}"
        assert candidate.evidence_case_ids == (f"case-{index}",)
        assert candidate.fit_reason.strip()

    creative = stub.generate(
        call_messages("SCRIPT_COAUTHOR"),
        StructuredCreativeTurn,
        "SCRIPT_COAUTHOR",
    )
    assert creative.used_term_ids == ("term-1", "term-2", "term-3")
    allowed_evidence = {"support-1", "support-2", "support-3"}
    assert creative.evidence_case_ids
    assert set(creative.evidence_case_ids) <= allowed_evidence


def test_16_bg03_human_readable_marked_proposal_produces_sentence_diff() -> None:
    """共创保留当前稿、新增含三词的多行人话，content确实变化。"""
    creative = DevLLMStub().generate(
        call_messages("SCRIPT_COAUTHOR"),
        StructuredCreativeTurn,
        "SCRIPT_COAUTHOR",
    )

    current = coauthor_payload()["current_script"]["content"]
    assert current in creative.complete_script
    assert creative.complete_script != current
    assert creative.complete_script.count("\n") >= 2
    for index in (1, 2, 3):
        assert f"词{index}" in creative.complete_script
    assert "【开发桩】" in creative.assistant_text


def test_16_bg04_same_call_is_byte_stable_across_instances() -> None:
    """相同四元组跨实例字节一致；request_id只改变call id。"""
    messages = call_messages("TREND_ADVISOR")
    first = DevLLMStub().generate_metered(
        messages, StructuredTrendRecommendation, "TREND_ADVISOR", "request-1"
    )
    second = DevLLMStub().generate_metered(
        messages, StructuredTrendRecommendation, "TREND_ADVISOR", "request-1"
    )
    other = DevLLMStub().generate_metered(
        messages, StructuredTrendRecommendation, "TREND_ADVISOR", "request-2"
    )

    assert first.output.model_dump(mode="json") == second.output.model_dump(mode="json")
    assert first.attempts == second.attempts
    assert other.output.model_dump(mode="json") == first.output.model_dump(mode="json")
    assert other.attempts[0].model_call_id != first.attempts[0].model_call_id


def test_16_bg04_input_order_is_canonicalized_where_contract_allows() -> None:
    """等价mapping键序与空白变化不改变输出，数组顺序按冻结语义保留。"""
    payload = trend_payload()
    reordered = {key: payload[key] for key in reversed(list(payload))}
    baseline = DevLLMStub().generate(
        call_messages("TREND_ADVISOR", payload),
        StructuredTrendRecommendation,
        "TREND_ADVISOR",
    )
    shuffled = DevLLMStub().generate(
        (
            Message(role=MessageRole.SYSTEM, content="TREND_ADVISOR system"),
            Message(role=MessageRole.USER, content=json.dumps(reordered, ensure_ascii=False)),
        ),
        StructuredTrendRecommendation,
        "TREND_ADVISOR",
    )
    assert baseline.model_dump(mode="json") == shuffled.model_dump(mode="json")


def test_16_bg04_adapter_has_no_network_time_random_or_secret_access() -> None:
    """源码AST与socket补丁同时证明离线性，秘密入口永不出现。"""
    source = Path(inspect.getsourcefile(DevLLMStub) or "").read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden_modules = {"random", "uuid", "time", "os", "socket", "urllib", "httpx", "requests"}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Attribute) and node.attr in {"now", "environ", "today"}:
            raise AssertionError(f"forbidden time/secret access: {node.attr}")
        elif isinstance(node, ast.Name) and node.id in {"Settings", "random", "uuid"}:
            raise AssertionError(f"forbidden symbol: {node.id}")
    assert imported.isdisjoint(forbidden_modules)

    def _blocked(*args: object, **kwargs: object) -> None:
        raise AssertionError("开发桩不得建立网络连接")

    original = socket.socket.connect
    socket.socket.connect = _blocked  # type: ignore[method-assign]
    try:
        for task_type in _TASKS:
            DevLLMStub().generate(call_messages(task_type), _SCHEMAS[task_type], task_type)
    finally:
        socket.socket.connect = original  # type: ignore[method-assign]


def test_16_bg02_stub_satisfies_llm_port_protocol() -> None:
    """桩同时实现generate与generate_metered两个端口方法。"""
    from app.domain.ports import LLMPort

    stub = DevLLMStub()
    assert isinstance(stub, LLMPort)


def _bad_trend(mutate: dict[str, Any]) -> dict[str, Any]:
    """返回按需破坏字段的热点载荷。"""
    payload = trend_payload()
    payload.update(mutate)
    return payload


def _bad_creative(mutate: dict[str, Any]) -> dict[str, Any]:
    """返回按需破坏字段的共创载荷。"""
    payload = coauthor_payload()
    payload.update(mutate)
    return payload


_BAD_PAYLOADS: tuple[tuple[str, object], ...] = (
    ("CASE_ANALYSIS", {**analysis_payload(), "sources": []}),
    (
        "CASE_ANALYSIS",
        {
            **analysis_payload(),
            "sources": [{**analysis_payload()["sources"][0], "kind": "NOT_A_KIND"}],
        },
    ),
    ("TREND_ADVISOR", _bad_trend({"categories": []})),
    (
        "TREND_ADVISOR",
        _bad_trend(
            {
                "categories": [
                    {**trend_payload()["categories"][0], "evidence_cases": []},
                ]
            }
        ),
    ),
    ("SCRIPT_COAUTHOR", _bad_creative({"top_items": []})),
    (
        "SCRIPT_COAUTHOR",
        _bad_creative(
            {
                "top_items": [
                    {**coauthor_payload()["top_items"][0], "evidence": {"support_cases": []}},
                ]
            }
        ),
    ),
    ("WEEKLY_LEXICON_EXTRACT", {**lexicon_payload(), "sources": []}),
    ("WEEKLY_LEXICON_EXTRACT", []),
)


@pytest.mark.parametrize(("task_type", "payload"), _BAD_PAYLOADS)
def test_16_bg02_bad_whitelist_material_fails_closed(task_type: str, payload: object) -> None:
    """缺白名单材料、未知kind或非mapping JSON都拒绝且不新增错误码。"""
    with pytest.raises(DomainError):
        DevLLMStub().generate(call_messages(task_type, payload), _SCHEMAS[task_type], task_type)
