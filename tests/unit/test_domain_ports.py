"""卡01端口白名单、结构契约与依赖边界测试。"""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_type_hints

from pydantic import BaseModel

from app.domain.ports import (
    CaseRepositoryPort,
    ClockPort,
    CrawlerPort,
    JobRepositoryPort,
    LexiconRepositoryPort,
    LexiconReviewRepositoryPort,
    LLMPort,
    ScriptRepositoryPort,
    SessionRepositoryPort,
    UsageRepositoryPort,
    WeeklyLexiconRepositoryPort,
)

ROOT = Path(__file__).parents[2]


class GeneratedAnswer(BaseModel):
    """用于验证 LLM 泛型返回类型的小型结构。"""

    answer: str


class FakeLLM:
    """按传入 schema 返回对应 Pydantic 对象的测试实现。"""

    def generate(
        self, messages: tuple, schema: type[GeneratedAnswer], task_type: str
    ) -> GeneratedAnswer:
        """返回固定结构化答案。"""
        del messages, task_type
        return schema(answer="ok")

    def generate_metered(
        self,
        messages: tuple,
        schema: type[GeneratedAnswer],
        task_type: str,
        request_id: str,
    ):
        """返回带空attempt列表的固定计量结果。"""
        from app.domain.entities import LLMGeneration

        del messages, task_type, request_id
        return LLMGeneration(output=schema(answer="ok"), attempts=())


def public_protocol_methods(protocol: type) -> set[str]:
    """提取 Protocol 自身声明的公开方法名。"""
    return {
        name
        for name, value in protocol.__dict__.items()
        if callable(value) and not name.startswith("_")
    }


def test_llm_port_generate_preserves_schema_return_type_contract() -> None:
    """LLM 端口应保持传入 schema 与返回类型的泛型关系。"""
    fake: LLMPort = FakeLLM()
    result = fake.generate((), GeneratedAnswer, "unit-test")
    hints = get_type_hints(LLMPort.generate)

    assert isinstance(fake, LLMPort)
    assert result == GeneratedAnswer(answer="ok")
    assert str(hints["return"]) == "~T"


def test_crawler_port_has_only_declared_operations() -> None:
    """爬虫端口不得扩出卡面白名单外操作。"""
    assert public_protocol_methods(CrawlerPort) == {
        "fetch_video",
        "fetch_comments",
        "search_by_keyword",
        "fetch_popular_bvids",
        "list_weekly_issues",
        "fetch_weekly_issue_bvids",
    }
    assert inspect.signature(CrawlerPort.search_by_keyword).return_annotation == "Sequence[str]"


def test_scheduler_port_signatures_are_frozen() -> None:
    """冻结第14卡新增任务租约与发现方法的参数、默认值和返回类型。"""
    expected = {
        JobRepositoryPort: {
            "scan_due_job_ids": "(self, now: 'datetime', limit: 'int') -> 'tuple[str, ...]'",
            "acquire_due_lease": (
                "(self, job_id: 'str', now: 'datetime', lease_until: 'datetime', "
                "max_attempts: 'int') -> 'JobRun | None'"
            ),
            "resume_due_retry": (
                "(self, job_id: 'str', now: 'datetime', lease_until: 'datetime', "
                "max_attempts: 'int') -> 'JobRun | None'"
            ),
            "renew_lease": (
                "(self, job_id: 'str', lease_token: 'datetime', now: 'datetime', "
                "new_lease_until: 'datetime') -> 'datetime | None'"
            ),
            "record_step_result_if_leased": (
                "(self, result: 'JobStepResult', lease_token: 'datetime', now: 'datetime') "
                "-> 'JobStepResult | None'"
            ),
            "read_step_checkpoint": (
                "(self, job_id: 'str', step_name: 'str') -> 'Mapping[str, object] | None'"
            ),
            "finish_if_leased": (
                "(self, job_id: 'str', lease_token: 'datetime', now: 'datetime', "
                "state: 'JobState', error_code: 'str | None', "
                "error_detail: 'str | None', retry_at: 'datetime | None') -> 'JobRun | None'"
            ),
            "max_ingested_weekly_issue_number": "(self) -> 'int | None'",
        },
        CrawlerPort: {
            "fetch_popular_bvids": (
                "(self, page: 'int' = 1, page_size: 'int' = 20) -> 'tuple[tuple[str, ...], bool]'"
            ),
            "list_weekly_issues": "(self) -> 'tuple[tuple[int, int], ...]'",
            "fetch_weekly_issue_bvids": "(self, number: 'int') -> 'tuple[str, ...]'",
        },
    }

    for protocol, signatures in expected.items():
        for name, signature in signatures.items():
            assert str(inspect.signature(getattr(protocol, name))) == signature


def test_clock_port_fixed_utc_now_is_repeatable() -> None:
    """固定时钟通过端口调用时应重复返回同一 UTC 时间。"""
    fixed = datetime(2026, 9, 7, 4, 30, tzinfo=UTC)

    class FixedClock:
        """返回单一固定时间的测试时钟。"""

        def now(self) -> datetime:
            """返回固定 UTC 时间。"""
            return fixed

    clock: ClockPort = FixedClock()

    assert isinstance(clock, ClockPort)
    assert clock.now() == clock.now()
    assert clock.now().utcoffset() == timedelta(0)


def test_repository_ports_expose_declared_method_whitelist() -> None:
    """所有仓储端口应精确暴露卡01批准的方法集合。"""
    expected = {
        CaseRepositoryPort: {
            "add",
            "list_visible",
            "revise",
            "soft_delete",
            "restore",
            "find_duplicate_candidates",
            "load_trend_context",
            "store_collection",
            "count_daily_collections",
        },
        LexiconRepositoryPort: {
            "list_active_terms",
            "resolve_alias",
            "aggregate_four_week_heat",
        },
        WeeklyLexiconRepositoryPort: {
            "append_contribution_set",
            "publish_statistics_set",
            "create_candidates",
            "start_or_get_run",
            "lock_or_load_inputs",
            "save_extraction_batch",
            "save_normalization_batch",
            "record_weekly_step",
            "finish_run",
        },
        SessionRepositoryPort: {
            "create",
            "get_owned",
            "list_owned",
            "rename",
            "soft_delete",
            "save_with_revision",
            "bind_scoring_run",
        },
        ScriptRepositoryPort: {
            "create_initial",
            "get_document_owned",
            "get_version_owned",
            "list_versions_owned",
            "get_proposal_owned",
            "list_proposals_owned",
            "get_decision_owned",
            "append_user_edit",
            "decide_proposal",
            "load_coauthor_context",
            "get_creative_turn_replay",
            "append_creative_turn",
            "confirm_direction",
        },
        UsageRepositoryPort: {
            "get_by_request_id",
            "reserve",
            "settle",
            "release",
        },
        JobRepositoryPort: {
            "acquire_lease",
            "record_step_result",
            "next_step_after_last_success",
            "finish",
            "scan_due_job_ids",
            "acquire_due_lease",
            "resume_due_retry",
            "renew_lease",
            "record_step_result_if_leased",
            "read_step_checkpoint",
            "finish_if_leased",
            "max_ingested_weekly_issue_number",
        },
        LexiconReviewRepositoryPort: {"approve_candidate", "reject_candidate"},
    }

    assert sum(len(method_names) for method_names in expected.values()) == 59
    for protocol, method_names in expected.items():
        assert public_protocol_methods(protocol) == method_names
        for method_name in method_names:
            signature = inspect.signature(getattr(protocol, method_name))
            assert signature.return_annotation is not inspect.Signature.empty
            assert all(
                parameter.annotation is not inspect.Parameter.empty
                for name, parameter in signature.parameters.items()
                if name != "self"
            )


def test_domain_modules_do_not_import_forbidden_dependencies() -> None:
    """领域模块只能依赖标准库和 Pydantic。"""
    forbidden_roots = {
        "sqlalchemy",
        "fastapi",
        "httpx",
        "app.application",
        "app.services",
        "app.repositories",
        "app.api",
    }

    for path in (ROOT / "app" / "domain").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        }
        imports.update(
            node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
        )
        assert not any(
            imported == forbidden or imported.startswith(f"{forbidden}.")
            for imported in imports
            for forbidden in forbidden_roots
        )
