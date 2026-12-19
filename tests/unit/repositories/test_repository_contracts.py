"""卡03a仓储实现、领域命令和分层契约测试。"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import get_args, get_origin, get_type_hints

from app.domain import entities
from app.domain.ports import (
    CaseRepositoryPort,
    IdentityRepositoryPort,
    JobRepositoryPort,
    LexiconRepositoryPort,
    LexiconReviewRepositoryPort,
    ScoringRepositoryPort,
    ScriptRepositoryPort,
    SessionRepositoryPort,
    UsageRepositoryPort,
    WeeklyLexiconRepositoryPort,
)
from app.repositories import (
    CaseRepository,
    JobRepository,
    LexiconRepository,
    LexiconReviewRepository,
    SessionRepository,
    UsageRepository,
    WeeklyLexiconRepository,
)
from app.repositories.identity import IdentityRepository
from app.repositories.scoring import ScoringRepository
from app.repositories.scripts import CreativeSessionRepository, ScriptRepository

ROOT = Path(__file__).parents[3]


def _public_methods(cls: type) -> set[str]:
    """返回类自身声明的公开方法名。"""
    return {
        name for name, value in cls.__dict__.items() if callable(value) and not name.startswith("_")
    }


def test_all_repository_ports_are_implemented_once() -> None:
    """最终合同必须精确提供九个实现和43个端口方法。"""
    expected = {
        IdentityRepository: (
            IdentityRepositoryPort,
            {
                "create_or_promote_admin",
                "create_user",
                "get_user_by_normalized_email",
                "get_user_by_id",
                "increment_token_version",
                "change_password",
                "get_or_create_guest_device",
                "get_guest_device",
                "list_users",
                "set_role",
                "set_status",
            },
        ),
        CaseRepository: (
            CaseRepositoryPort,
            {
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
        ),
        LexiconRepository: (
            LexiconRepositoryPort,
            {"list_active_terms", "resolve_alias", "aggregate_four_week_heat"},
        ),
        CreativeSessionRepository: (
            SessionRepositoryPort,
            {
                "create",
                "get_owned",
                "list_owned",
                "rename",
                "soft_delete",
                "save_with_revision",
                "bind_scoring_run",
            },
        ),
        JobRepository: (
            JobRepositoryPort,
            {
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
        ),
        WeeklyLexiconRepository: (
            WeeklyLexiconRepositoryPort,
            {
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
        ),
        UsageRepository: (
            UsageRepositoryPort,
            {"get_by_request_id", "reserve", "settle", "release"},
        ),
        LexiconReviewRepository: (
            LexiconReviewRepositoryPort,
            {"approve_candidate", "reject_candidate"},
        ),
        ScoringRepository: (
            ScoringRepositoryPort,
            {
                "category_is_active",
                "get_published_statistics_set",
                "get_scoring_result",
                "load_scoring_context",
                "save_scoring_run",
                "session_is_usable",
            },
        ),
        ScriptRepository: (
            ScriptRepositoryPort,
            {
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
        ),
    }

    assert sum(len(methods) for _, methods in expected.values()) == 76
    for implementation, (protocol, methods) in expected.items():
        assert _public_methods(implementation) == methods
        assert issubclass(implementation, protocol)
        for method in methods:
            hints = get_type_hints(getattr(implementation, method))
            assert "return" in hints


def test_repository_layer_has_no_forbidden_imports_or_orm_returns() -> None:
    """仓储不得反向依赖上层，公开签名也不得暴露ORM模型。"""
    forbidden = {
        "app.services",
        "app.agents",
        "app.application",
        "app.api",
        "frontend",
        "hf_space",
    }
    repository_files = sorted((ROOT / "app/repositories").glob("*.py"))
    assert {path.name for path in repository_files} == {
        "__init__.py",
        "api.py",
        "baseline_seeding.py",
        "cases.py",
        "jobs.py",
        "identity.py",
        "lexicon.py",
        "reviews.py",
        "scoring.py",
        "scripts.py",
        "sessions.py",
        "usage.py",
        "weekly_lexicon.py",
    }

    for path in repository_files:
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
            imported == denied or imported.startswith(f"{denied}.")
            for imported in imports
            for denied in forbidden
        )

    for implementation in (
        IdentityRepository,
        CaseRepository,
        LexiconRepository,
        SessionRepository,
        JobRepository,
        WeeklyLexiconRepository,
        UsageRepository,
        LexiconReviewRepository,
        ScriptRepository,
        CreativeSessionRepository,
    ):
        for method_name in _public_methods(implementation):
            signature = inspect.signature(getattr(implementation, method_name))
            assert "app.db.models" not in str(signature)


def test_repository_command_dtos_cover_required_columns() -> None:
    """B1至B8批准后的DTO字段、枚举和端口签名必须逐项匹配。"""
    expected_new_fields = {
        "CollectionPersistResult": {"case_id", "duplicate"},
        "CaseCreateCommand": {
            "id",
            "platform",
            "external_id",
            "canonical_url",
            "title",
            "collected_at",
            "author",
            "description",
            "transcript",
            "transcript_source",
            "published_at",
            "views",
            "likes",
            "content_hash",
            "raw_metadata_json",
            "retention",
            "duplicate_of_id",
        },
        "CaseDuplicateQuery": {"platform", "external_id", "canonical_url", "content_hash"},
        "ContributionItem": {"id", "cluster_id", "occurrence_count", "document_present"},
        "AppendContributionSetCommand": {
            "id",
            "case_id",
            "week_start",
            "revision_no",
            "input_item_id",
            "source_analysis_id",
            "normalization_json",
            "supersedes_set_id",
            "contributions",
        },
        "StatisticsSetCaseInput": {
            "case_id",
            "week_start",
            "contribution_set_id",
            "eligible",
            "exclusion_reason",
        },
        "StatisticsSnapshotInput": {
            "id",
            "cluster_id",
            "week_start",
            "occurrence_count",
            "document_count",
            "representative_name",
            "computed_at",
            "stats_revision",
            "eligibility_revision",
        },
        "PublishStatisticsSetCommand": {
            "id",
            "run_id",
            "window_start",
            "window_end",
            "stats_revision",
            "eligibility_revision",
            "rules_json",
            "manifest_hash",
            "cases",
            "snapshots",
        },
        "LexiconCandidateCreate": {
            "id",
            "run_id",
            "cluster_id",
            "proposed_name",
            "four_week_occurrences",
            "four_week_documents",
            "active_weeks",
            "stability_score",
            "statistics_set_id",
            "supersedes_candidate_id",
            "status",
        },
        "UsagePrincipal": {"principal_type", "user_id", "guest_device_id"},
        "ApprovedAlias": {"alias", "normalized_alias"},
        "LLMAttempt": {
            "model_call_id",
            "input_tokens",
            "output_tokens",
            "estimated_cost",
            "provider_called",
            "zero_consumption_proven",
            "retryable",
            "retry_after_seconds",
        },
        "TrendEvidenceCase": {
            "case_id",
            "analysis_id",
            "case_revision",
            "category_id",
            "category_confidence",
            "platform",
            "title",
            "collected_at",
            "views",
            "likes",
        },
        "TrendCandidate": {
            "category_id",
            "category_name",
            "case_count",
            "views_sum",
            "likes_sum",
            "latest_collected_at",
            "evidence_cases",
            "fit_reason",
        },
        "TrendRecommendation": {
            "session_id",
            "window_start",
            "window_end",
            "input_hash",
            "candidates",
            "assistant_text",
            "proposal",
            "replayed",
        },
        "TrendContextQuery": {
            "session_id",
            "script_id",
            "owner",
            "user_direction",
            "editor_version_id",
            "category_ids",
            "window_start",
            "window_end",
        },
        "TrendContext": {
            "session_id",
            "script_id",
            "current_version_id",
            "window_start",
            "window_end",
            "categories",
        },
        "ConfirmDirectionCommand": {
            "session_id",
            "script_id",
            "owner",
            "proposal_id",
            "expected_version_id",
            "category_id",
            "category_name",
            "user_direction",
            "evidence_case_ids",
            "trend_input_hash",
            "confirmed_at",
            "expected_revision",
        },
        "ConfirmedDirectionResult": {
            "direction",
            "proposal_decision",
            "document",
            "resulting_version",
        },
        "BindScoringRunCommand": {
            "session_id",
            "owner",
            "scoring_run_id",
            "expected_revision",
        },
        "CreativeTurnCommand": {
            "session_id",
            "script_id",
            "owner",
            "principal",
            "message",
            "editor_version_id",
            "scoring_run_id",
        },
        "CoauthorContext": {
            "session_id",
            "script_id",
            "current_version",
            "last_ai_version",
            "detected_user_edits",
            "confirmed_direction",
            "scoring_result",
            "recent_messages",
        },
        "StructuredCreativeTurn": {
            "assistant_text",
            "complete_script",
            "used_term_ids",
            "evidence_case_ids",
        },
        "AppendCreativeTurnCommand": {
            "task_type",
            "input_hash",
            "user_message_id",
            "assistant_message_id",
            "proposal_id",
            "model_call_id",
            "session_id",
            "script_id",
            "owner",
            "expected_current_version_id",
            "user_message",
            "assistant_text",
            "proposal_content",
            "unified_diff",
            "created_at",
        },
        "CreativeTurnResult": {
            "input_hash",
            "user_message_id",
            "assistant_message_id",
            "assistant_text",
            "proposal",
            "detected_user_edits",
            "selected_psychology",
            "evidence_case_ids",
            "replayed",
        },
        "ManagedUser": {"id", "normalized_email", "role", "status", "created_at"},
        "UserListQuery": {"cursor", "limit", "role", "status"},
        "ManagedUserPage": {"items", "next_cursor"},
        "AdminBootstrapResult": {
            "user",
            "created",
            "role_changed",
            "status_changed",
            "password_reset",
        },
    }
    assert sum(len(fields) for fields in expected_new_fields.values()) == 203
    for name, fields in expected_new_fields.items():
        assert set(getattr(entities, name).model_fields) == fields

    expected_expanded_fields = {
        "CaseListQuery": {
            "search_text",
            "limit",
            "offset",
            "platform",
            "collected_from",
            "collected_before",
            "sort",
        },
        "CaseRevisionPatch": {
            "title",
            "tags",
            "transcript",
            "description",
            "published_at",
            "views",
            "likes",
            "reason",
            "actor_user_id",
        },
        "ContributionSet": {
            "id",
            "case_id",
            "week_start",
            "revision_no",
            "input_item_id",
            "source_analysis_id",
            "normalization_json",
            "supersedes_set_id",
            "status",
            "created_at",
            "contributions",
        },
        "StatisticsSet": {
            "id",
            "run_id",
            "window_start",
            "window_end",
            "stats_revision",
            "eligibility_revision",
            "rules_json",
            "manifest_hash",
            "status",
            "created_at",
            "cases",
            "snapshots",
        },
        "LexiconCandidate": {
            "id",
            "run_id",
            "cluster_id",
            "proposed_name",
            "four_week_occurrences",
            "four_week_documents",
            "active_weeks",
            "stability_score",
            "statistics_set_id",
            "supersedes_candidate_id",
            "status",
            "created_at",
        },
        "UsageEvent": {
            "id",
            "principal_type",
            "user_id",
            "guest_device_id",
            "session_id",
            "request_id",
            "status",
            "counted_requests",
            "reserved_tokens",
            "input_tokens",
            "output_tokens",
            "estimated_cost",
            "policy_version",
            "created_at",
        },
        "UsageReservation": {
            "principal",
            "request_id",
            "policy_version",
            "reserved_tokens",
            "session_id",
        },
        "UsageSettlement": {
            "principal",
            "request_id",
            "business_date",
            "input_tokens",
            "output_tokens",
            "estimated_cost",
        },
        "CandidateApproval": {
            "candidate_id",
            "reviewer_id",
            "canonical_name",
            "expected_statistics_set_id",
            "normalized_name",
            "definition",
            "reason",
            "aliases",
        },
        "CandidateRejection": {
            "candidate_id",
            "reviewer_id",
            "reason",
            "expected_statistics_set_id",
        },
    }
    for name, fields in expected_expanded_fields.items():
        assert set(getattr(entities, name).model_fields) == fields

    assert [item.value for item in entities.ContributionSetStatus] == ["BUILDING", "READY"]
    assert [item.value for item in entities.StatisticsSetStatus] == ["BUILDING", "PUBLISHED"]
    assert [item.value for item in entities.UserStatus] == ["enabled", "disabled"]

    identity_methods = {
        name
        for name, value in IdentityRepositoryPort.__dict__.items()
        if callable(value) and not name.startswith("_")
    }
    assert identity_methods == {
        "create_user",
        "get_user_by_normalized_email",
        "get_user_by_id",
        "increment_token_version",
        "change_password",
        "get_or_create_guest_device",
        "get_guest_device",
        "create_or_promote_admin",
        "list_users",
        "set_role",
        "set_status",
    }

    case_hints = get_type_hints(CaseRepositoryPort.add)
    assert case_hints["command"] is entities.CaseCreateCommand
    duplicate_hints = get_type_hints(CaseRepositoryPort.find_duplicate_candidates)
    assert duplicate_hints["query"] is entities.CaseDuplicateQuery
    restore_parameters = inspect.signature(CaseRepositoryPort.restore).parameters
    assert list(restore_parameters) == [
        "self",
        "case_id",
        "expected_revision",
        "reason",
        "actor_user_id",
    ]
    append_hints = get_type_hints(WeeklyLexiconRepositoryPort.append_contribution_set)
    assert append_hints["command"] is entities.AppendContributionSetCommand
    publish_hints = get_type_hints(WeeklyLexiconRepositoryPort.publish_statistics_set)
    assert publish_hints["command"] is entities.PublishStatisticsSetCommand
    candidate_hints = get_type_hints(WeeklyLexiconRepositoryPort.create_candidates)
    assert get_origin(candidate_hints["commands"]) is not None
    assert get_args(candidate_hints["commands"]) == (entities.LexiconCandidateCreate,)
    usage_get_hints = get_type_hints(UsageRepositoryPort.get_by_request_id)
    usage_release_hints = get_type_hints(UsageRepositoryPort.release)
    assert usage_get_hints["principal"] is entities.UsagePrincipal
    assert usage_release_hints["principal"] is entities.UsagePrincipal
