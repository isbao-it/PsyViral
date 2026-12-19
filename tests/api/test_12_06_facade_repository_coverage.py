"""12-06补充：应用门面部分成功与生产读仓储分支。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.application.api import ApiFacade
from app.core.config import Settings
from app.domain.entities import DomainError, PrincipalType, SessionOwner, UsagePrincipal
from tests.api._support import ApiHarness


class AdminAuth:
    """只实现门面实时ADMIN复核所需的身份替身。"""

    def require_role(self, principal: UsagePrincipal, role: object) -> None:
        """断言门面没有替换可信主体。"""
        assert principal.user_id == "admin-1"
        assert str(role) == "ADMIN"


class CandidateReads:
    """提供批准、拒绝与单项失败所需的候选投影。"""

    def get_candidate(self, candidate_id: str) -> dict[str, object] | None:
        """缺失候选返回None，其余返回含重复规范名的真实形态。"""
        if candidate_id == "missing":
            return None
        return {
            "proposed_name": "稀缺感",
            "aliases": ("稀缺感", "错失恐惧"),
        }

    def list_cases(self, **kwargs: object) -> tuple[list[dict[str, object]], None, int]:
        """记录门面允许的筛选参数并返回一条安全投影。"""
        assert kwargs == {
            "search_text": "故事",
            "platform": "bilibili",
            "visible": True,
            "cursor": "case-0",
            "limit": 10,
            "include_hidden": True,
        }
        return [{"id": "case-1"}], None, 1

    def get_case(self, case_id: str, *, include_hidden: bool) -> dict[str, object] | None:
        """返回存在案例，并为missing返回空。"""
        assert include_hidden is True
        return None if case_id == "missing" else {"id": case_id}

    def list_case_duplicates(self, case_id: str) -> list[dict[str, object]]:
        """返回冻结的重复案例投影。"""
        return [{"case_id": case_id, "match": "exact_reference", "score": 1.0}]

    def list_sessions(
        self,
        owner: SessionOwner,
        cursor: str | None,
        limit: int,
    ) -> tuple[list[dict[str, object]], None]:
        """返回可信用户的一条会话侧栏投影。"""
        assert owner.user_id == "admin-1"
        assert (cursor, limit) == (None, 20)
        return [{"id": "session-1"}], None

    def get_session_detail(
        self,
        session_id: str,
        owner: SessionOwner,
    ) -> dict[str, object] | None:
        """返回会话详情，并为missing返回空。"""
        assert owner.user_id == "admin-1"
        return None if session_id == "missing" else {"id": session_id}


class PartialReviewService:
    """记录门面构造的批准/拒绝命令。"""

    def __init__(self) -> None:
        """建立命令记录。"""
        self.commands: list[Any] = []

    def approve(self, principal: UsagePrincipal, command: Any) -> Any:
        """返回批准后的词条。"""
        assert principal.user_id == "admin-1"
        self.commands.append(command)
        return SimpleNamespace(id="term-1")

    def reject(self, principal: UsagePrincipal, command: Any) -> Any:
        """返回拒绝后的候选状态。"""
        assert principal.user_id == "admin-1"
        self.commands.append(command)
        return SimpleNamespace(status=SimpleNamespace(value="REJECTED"))


class CaseWriteService:
    """记录门面生成的案例修订命令并返回状态投影原料。"""

    def revise(self, case_id: str, expected_revision: int, patch: Any) -> Any:
        """验证可信审核人进入领域补丁。"""
        assert (case_id, expected_revision) == ("case-1", 7)
        assert patch.actor_user_id == "admin-1"
        assert patch.title == "修订标题"
        return SimpleNamespace(
            id=case_id,
            revision=8,
            visible=True,
            deleted_at=None,
        )


def test_facade_review_candidates_preserves_partial_success() -> None:
    """批准、拒绝、失败逐项返回，失败项不回滚前两项。"""
    reviews = PartialReviewService()
    facade = ApiFacade(
        auth=AdminAuth(),
        reads=CandidateReads(),
        clock=SimpleNamespace(now=lambda: None),
        settings=Settings(jwt_secret="j" * 32, guest_device_hmac_secret="g" * 32),
        reviews=reviews,
        cases=CaseWriteService(),
    )
    principal = UsagePrincipal(principal_type=PrincipalType.USER, user_id="admin-1")
    payload = tuple(
        {
            "candidate_id": candidate_id,
            "decision": decision,
            "reason": "人工裁定",
            "expected_statistics_set_id": "stats-1",
        }
        for candidate_id, decision in (
            ("approve", "APPROVE"),
            ("reject", "REJECT"),
            ("missing", "APPROVE"),
        )
    )

    result = facade.review_candidates(principal, payload)

    assert [item["status"] for item in result["results"]] == [
        "APPROVED",
        "REJECTED",
        None,
    ]
    assert result["results"][2]["error"]["code"] == "candidate_not_reviewable"
    assert len(reviews.commands) == 2
    assert reviews.commands[0].reviewer_id == "admin-1"
    assert [alias.alias for alias in reviews.commands[0].aliases] == ["错失恐惧"]

    cases = facade.list_cases(
        principal,
        search_text="故事",
        platform="bilibili",
        visible=True,
        cursor="case-0",
        limit=10,
    )
    assert cases == {"items": [{"id": "case-1"}], "next_cursor": None, "total": 1}
    assert facade.get_case(principal, "case-1") == {"id": "case-1"}
    with pytest.raises(DomainError, match="not_found"):
        facade.get_case(principal, "missing")
    assert facade.case_duplicates(principal, "case-1")["items"][0]["score"] == 1.0
    assert facade.list_sessions(principal, None, 20)["items"] == [{"id": "session-1"}]
    assert facade.get_session(principal, "session-1") == {"id": "session-1"}
    with pytest.raises(DomainError, match="not_found"):
        facade.get_session(principal, "missing")
    assert facade.revise_case(
        principal,
        "case-1",
        7,
        {"title": "修订标题"},
        "纠正标题",
    ) == {
        "id": "case-1",
        "revision": 8,
        "visible": True,
        "deleted_at": None,
        "analysis_stale": True,
    }


def test_production_read_repository_projects_filters_owners_and_cursors(
    api: ApiHarness,
) -> None:
    """真SQLite覆盖案例、用量、会话、消息和提案的安全读取分支。"""
    reads = api.runtime.facade._reads
    user = UsagePrincipal(principal_type=PrincipalType.USER, user_id=api.user_id)
    owner = SessionOwner(user_id=api.user_id)
    case_id = api.case("case-r08-coverage")
    first_session = api.session()
    second_session = api.session()
    api.proposal(second_session, "proposal-r08-coverage")

    visible, next_case, total = reads.list_cases(
        search_text="案例",
        platform="bilibili",
        visible=True,
        cursor="",
        limit=1,
        include_hidden=True,
    )
    assert len(visible) == 1
    assert next_case == visible[0]["id"]
    assert total >= 1
    public, _, _ = reads.list_cases(
        search_text=None,
        platform=None,
        visible=None,
        cursor=None,
        limit=100,
        include_hidden=False,
    )
    assert case_id in {item["id"] for item in public}
    assert reads.get_case(case_id, include_hidden=False)["transcript_available"] is True
    assert reads.list_case_duplicates(case_id) == []
    with pytest.raises(DomainError, match="not_found"):
        reads.list_case_duplicates("missing-case")

    quota, raw_device_id, guest_token = api.runtime.facade.bootstrap_guest()
    guest = api.runtime.facade.authenticate(None, raw_device_id, guest_token)
    assert reads.get_guest_quota(guest.guest_device_id)["remaining"] == quota["remaining"]
    assert reads.get_guest_quota("missing-guest") is None
    assert reads.get_usage(user)["request_count"] == 0
    assert reads.get_usage(guest)["request_count"] == 0
    system = UsagePrincipal(principal_type=PrincipalType.SYSTEM)
    assert reads.get_usage(system)["request_count"] == 0

    sessions, next_session = reads.list_sessions(owner, "", 1)
    assert len(sessions) == 1
    assert next_session == sessions[0]["id"]
    detail = reads.get_session_detail(second_session["id"], owner)
    assert detail["script"]["content"] == ""
    assert detail["pending_proposals"] == ["proposal-r08-coverage"]
    assert reads.get_session_detail("missing-session", owner) is None

    messages, next_message = reads.list_messages(second_session["id"], owner, None, 1)
    assert len(messages) == 1
    assert next_message == messages[0]["id"]
    older, _ = reads.list_messages(second_session["id"], owner, messages[0]["id"], 50)
    assert all(item["sequence_no"] < messages[0]["sequence_no"] for item in older)
    reads.list_messages(second_session["id"], owner, "missing-message", 50)
    with pytest.raises(DomainError, match="not_found"):
        reads.list_messages(first_session["id"], SessionOwner(user_id="other"), None, 50)
