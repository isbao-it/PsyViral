"""卡10审核服务授权与公开契约测试。"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from typing import Any

import pytest

from app.domain.entities import (
    ApprovedAlias,
    CandidateApproval,
    CandidateRejection,
    DomainError,
    LexiconCandidate,
    LexiconCandidateStatus,
    PrincipalType,
    PsychTerm,
    Role,
    TermStatus,
    UsagePrincipal,
)
from app.services.review import ReviewService


class FakeAuthService:
    """以可控实时用户记录模拟AuthService的角色检查。"""

    def __init__(self, users: dict[str, tuple[str, Role]]) -> None:
        self.users = users

    def require_role(self, principal: UsagePrincipal, required_role: Role) -> None:
        """按主体、实时状态与角色执行与AuthService相同的拒绝语义。"""
        if principal.principal_type is not PrincipalType.USER or principal.user_id is None:
            raise DomainError("permission_denied")
        status_role = self.users.get(principal.user_id)
        if (
            status_role is None
            or status_role[0] != "enabled"
            or status_role[1] is not required_role
        ):
            raise DomainError("permission_denied")


class SpyReviewRepository:
    """记录服务是否越过授权边界调用审核仓储。"""

    def __init__(self) -> None:
        now = datetime(2026, 9, 18, tzinfo=UTC)
        self.approved = PsychTerm(
            id="term-1",
            canonical_name="好奇",
            normalized_name="好奇",
            definition="定义",
            status=TermStatus.ACTIVE,
            source="REVIEW",
            approved_at=now,
            approved_by="admin",
            created_at=now,
        )
        self.rejected = LexiconCandidate(
            id="candidate-1",
            run_id="run-1",
            cluster_id="cluster-1",
            proposed_name="好奇",
            four_week_occurrences=8,
            four_week_documents=4,
            active_weeks=4,
            stability_score=1.0,
            statistics_set_id="stats-1",
            status=LexiconCandidateStatus.REJECTED,
            created_at=now,
        )
        self.calls: list[tuple[str, Any]] = []

    def approve_candidate(self, command: CandidateApproval) -> PsychTerm:
        """记录批准调用并返回固定正式词。"""
        self.calls.append(("approve", command))
        return self.approved

    def reject_candidate(self, command: CandidateRejection) -> LexiconCandidate:
        """记录拒绝调用并返回固定终态候选。"""
        self.calls.append(("reject", command))
        return self.rejected


def _approval(reviewer_id: str = "admin") -> CandidateApproval:
    """构造服务层批准命令。"""
    return CandidateApproval(
        candidate_id="candidate-1",
        reviewer_id=reviewer_id,
        canonical_name="好奇",
        expected_statistics_set_id="stats-1",
        normalized_name="好奇",
        definition="定义",
        reason="证据充分",
        aliases=(ApprovedAlias(alias="好奇心", normalized_alias="好奇心"),),
    )


def _rejection(reviewer_id: str = "admin") -> CandidateRejection:
    """构造服务层拒绝命令。"""
    return CandidateRejection(
        candidate_id="candidate-1",
        reviewer_id=reviewer_id,
        reason="证据不足",
        expected_statistics_set_id="stats-1",
    )


def test_gwt_10_01_only_live_admin_self_can_reach_repository() -> None:
    """普通、禁用、游客和伪造审核人均permission_denied且仓储零调用。"""
    users = {
        "admin": ("enabled", Role.ADMIN),
        "user": ("enabled", Role.USER),
        "disabled": ("disabled", Role.ADMIN),
    }
    repository = SpyReviewRepository()
    service = ReviewService(repository, FakeAuthService(users))  # type: ignore[arg-type]
    denied = (
        (UsagePrincipal(principal_type=PrincipalType.USER, user_id="user"), _approval("user")),
        (
            UsagePrincipal(principal_type=PrincipalType.USER, user_id="disabled"),
            _approval("disabled"),
        ),
        (
            UsagePrincipal(principal_type=PrincipalType.GUEST, guest_device_id="guest"),
            _approval("admin"),
        ),
        (UsagePrincipal(principal_type=PrincipalType.USER, user_id="admin"), _approval("other")),
    )
    for principal, command in denied:
        with pytest.raises(DomainError, match="permission_denied"):
            service.approve(principal, command)
    assert repository.calls == []

    admin = UsagePrincipal(principal_type=PrincipalType.USER, user_id="admin")
    assert service.approve(admin, _approval()) is repository.approved
    assert service.reject(admin, _rejection()) is repository.rejected
    assert [name for name, _ in repository.calls] == ["approve", "reject"]


def test_gwt_10_07_public_signatures_and_source_guard_are_frozen() -> None:
    """服务公开签名保持冻结，源码不引入HTTP、LLM或QUEUED。"""
    assert list(inspect.signature(ReviewService.approve).parameters) == [
        "self",
        "principal",
        "command",
    ]
    assert list(inspect.signature(ReviewService.reject).parameters) == [
        "self",
        "principal",
        "command",
    ]
    source = inspect.getsource(inspect.getmodule(ReviewService))
    for forbidden in ("http", "llm", "queued"):
        assert forbidden not in source.lower()
