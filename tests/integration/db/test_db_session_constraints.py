"""所有权真值表和剧本审计的持久化约束。"""

from collections.abc import Callable
from typing import Any

import pytest


def test_chat_session_owner_truth_table(db_rows: Any) -> None:
    """四种所有权组合中只有单user或单guest可提交。"""
    db_rows.insert("users")
    db_rows.insert("guest_devices")
    db_rows.insert("chat_sessions", id="user-only", user_id="u1", guest_device_id=None)
    db_rows.insert("chat_sessions", id="guest-only", user_id=None, guest_device_id="g1")
    assert db_rows.count("chat_sessions") == 2
    for user, guest in (("u1", "g1"), (None, None)):
        db_rows.reject(
            "chat_sessions",
            "ck_chat_sessions_exactly_one_owner",
            id="bad",
            user_id=user,
            guest_device_id=guest,
        )
        assert db_rows.count("chat_sessions") == 2


def test_session_script_minimum_graph_and_audit_uniques(script_graph: Any) -> None:
    """六表各1行，三个审计唯一键分别拒绝重复且不污染图。"""
    tables = (
        "chat_sessions",
        "script_documents",
        "script_versions",
        "ai_proposals",
        "proposal_decisions",
        "chat_messages",
    )
    assert {t: script_graph.count(t) for t in tables} == dict.fromkeys(tables, 1)
    for table, columns, name in (
        ("script_versions", ["script_id", "version_no"], "uq_script_versions_script_id_version_no"),
        ("proposal_decisions", ["proposal_id"], "uq_proposal_decisions_proposal_id"),
        ("chat_messages", ["session_id", "sequence_no"], "uq_chat_messages_session_id_sequence_no"),
    ):
        script_graph.unique(table, name, columns)
        script_graph.reject(table, id="duplicate")
        assert {t: script_graph.count(t) for t in tables} == dict.fromkeys(tables, 1)


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("users", "role"),
        ("chat_messages", "role"),
        ("script_versions", "origin"),
        ("ai_proposals", "status"),
        ("usage_events", "principal_type"),
        ("usage_events", "status"),
        ("job_steps", "step_name"),
        ("job_steps", "status"),
        ("job_runs", "status"),
    ],
)
def test_invalid_enum_value_is_rejected_by_named_check(
    invalid_enum: Callable, table: str, column: str
) -> None:
    """参数化覆盖全部九个枚举列，明确命中对应CHECK。"""
    invalid_enum(table, column)


def test_invalid_chat_message_role_is_rejected_by_named_check(invalid_enum: Callable) -> None:
    """消息角色错误不能持久化。"""
    invalid_enum("chat_messages", "role")


def test_invalid_script_origin_is_rejected_by_named_check(invalid_enum: Callable) -> None:
    """剧本版本来源错误不能持久化。"""
    invalid_enum("script_versions", "origin")


def test_invalid_proposal_status_is_rejected_by_named_check(invalid_enum: Callable) -> None:
    """提案状态错误不能持久化。"""
    invalid_enum("ai_proposals", "status")
