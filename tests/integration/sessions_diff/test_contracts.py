"""GWT-01：卡05端口、DTO与分层契约。"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from app.domain import entities, ports


def test_sessions_diff_contracts_and_layering_match_approved_gate() -> None:
    """批准的九方法、DTO字段与服务依赖方向必须逐字稳定。"""
    expected_methods = {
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
    }
    assert {
        name
        for name, value in inspect.getmembers(ports.ScriptRepositoryPort, inspect.isfunction)
        if not name.startswith("_")
    } == expected_methods
    expected_fields = {
        "ScriptDocument": (
            "id",
            "session_id",
            "title",
            "current_version_id",
            "last_ai_version_id",
            "created_at",
            "updated_at",
        ),
        "ScriptVersion": (
            "id",
            "script_id",
            "version_no",
            "base_version_id",
            "origin",
            "content",
            "unified_diff",
            "content_hash",
            "created_at",
        ),
        "ProposalDecisionRecord": (
            "id",
            "proposal_id",
            "decision",
            "expected_version_id",
            "resulting_version_id",
            "created_at",
        ),
        "CreateInitialScriptCommand": (
            "script_id",
            "session_id",
            "owner",
            "title",
            "version_id",
            "content",
            "content_hash",
            "created_at",
        ),
        "AppendUserEditCommand": (
            "script_id",
            "owner",
            "expected_version_id",
            "new_version_id",
            "content",
            "unified_diff",
            "content_hash",
            "created_at",
        ),
        "DecideProposalCommand": (
            "proposal_id",
            "owner",
            "target",
            "expected_version_id",
            "new_version_id",
            "unified_diff",
            "content_hash",
            "decided_at",
        ),
        "ScriptMutationResult": (
            "document",
            "version",
            "appended",
            "superseded_proposals",
        ),
        "ProposalDecisionResult": (
            "proposal",
            "decision",
            "document",
            "resulting_version",
            "superseded_proposals",
        ),
        "LineChange": (
            "tag",
            "old_start",
            "old_end",
            "new_start",
            "new_end",
            "old_lines",
            "new_lines",
        ),
        "InlineChange": (
            "tag",
            "old_line",
            "new_line",
            "old_start",
            "old_end",
            "new_start",
            "new_end",
            "old_text",
            "new_text",
        ),
        "DiffResult": (
            "unified_diff",
            "line_changes",
            "inline_changes",
            "before_ends_with_newline",
            "after_ends_with_newline",
        ),
    }
    for name, fields in expected_fields.items():
        assert tuple(getattr(entities, name).model_fields) == fields
    assert tuple(entities.AIProposal.model_fields) == (
        "id",
        "script_id",
        "session_id",
        "based_on_version_id",
        "content",
        "decision",
        "unified_diff",
        "created_at",
        "decided_at",
    )
    assert {item.value for item in entities.ProposalTerminalDecision} == {
        "ACCEPTED",
        "REJECTED",
        "SUPERSEDED",
    }
    service_tree = ast.parse(Path("app/services/sessions.py").read_text(encoding="utf-8"))
    imported = {
        node.module or "" for node in ast.walk(service_tree) if isinstance(node, ast.ImportFrom)
    }
    assert not any(name.startswith(("sqlalchemy", "app.db")) for name in imported)
