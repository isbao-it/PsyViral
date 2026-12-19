"""卡01纯内存状态机测试。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.domain.entities import (
    AIProposal,
    DomainError,
    JobRun,
    JobState,
    PipelineStep,
    PrincipalType,
    ProposalDecision,
    UsageEvent,
    UsageStatus,
)


def make_proposal(decision: ProposalDecision = ProposalDecision.PENDING) -> AIProposal:
    """构造指定状态的提案。"""
    return AIProposal(
        id="proposal-1",
        script_id="script-1",
        session_id="session-1",
        based_on_version_id="version-1",
        content="新剧本",
        decision=decision,
    )


def make_usage(status: UsageStatus = UsageStatus.RESERVED) -> UsageEvent:
    """构造指定状态并带幂等请求号的用量事件。"""
    return UsageEvent(
        id="usage-1",
        principal_type=PrincipalType.GUEST,
        user_id=None,
        guest_device_id="guest-1",
        session_id=None,
        request_id="request-1",
        status=status,
        counted_requests=0,
        reserved_tokens=0,
        input_tokens=0,
        output_tokens=0,
        estimated_cost=0,
        policy_version="test-v1",
        created_at=datetime(2026, 9, 7, tzinfo=UTC),
    )


def assert_domain_error(exc_info: pytest.ExceptionInfo[DomainError], code: str) -> None:
    """断言领域状态机抛出指定稳定错误码。"""
    assert exc_info.value.code == code


def test_proposal_pending_to_accepted() -> None:
    """PENDING 提案在版本一致时可迁移到 ACCEPTED。"""
    original = make_proposal()

    changed = original.transition(ProposalDecision.ACCEPTED, current_version_id="version-1")

    assert changed.decision is ProposalDecision.ACCEPTED
    assert changed.based_on_version_id == original.based_on_version_id
    assert original.decision is ProposalDecision.PENDING


def test_proposal_pending_to_rejected() -> None:
    """PENDING 提案可迁移到 REJECTED。"""
    original = make_proposal()
    changed = original.transition(ProposalDecision.REJECTED)

    assert changed.decision is ProposalDecision.REJECTED
    assert original.decision is ProposalDecision.PENDING


def test_proposal_pending_to_superseded() -> None:
    """PENDING 提案可迁移到 SUPERSEDED。"""
    original = make_proposal()
    changed = original.transition(ProposalDecision.SUPERSEDED)

    assert changed.decision is ProposalDecision.SUPERSEDED
    assert original.decision is ProposalDecision.PENDING


def assert_terminal_proposal_transition_is_rejected(
    current: ProposalDecision, target: ProposalDecision
) -> None:
    """测试辅助：三个提案终态均不可继续迁移。"""
    original = make_proposal(current)
    with pytest.raises(DomainError) as exc_info:
        original.transition(target, current_version_id="version-1")

    assert_domain_error(exc_info, "invalid_proposal_transition")
    assert original.decision is current


def test_proposal_accepted_rejects_transition_and_keeps_state() -> None:
    """ACCEPTED 再迁移应失败且保留原状态。"""
    assert_terminal_proposal_transition_is_rejected(
        ProposalDecision.ACCEPTED, ProposalDecision.REJECTED
    )


def test_proposal_rejected_rejects_transition_and_keeps_state() -> None:
    """REJECTED 再迁移应失败且保留原状态。"""
    assert_terminal_proposal_transition_is_rejected(
        ProposalDecision.REJECTED, ProposalDecision.ACCEPTED
    )


def test_proposal_superseded_rejects_transition_and_keeps_state() -> None:
    """SUPERSEDED 再迁移应失败且保留原状态。"""
    assert_terminal_proposal_transition_is_rejected(
        ProposalDecision.SUPERSEDED, ProposalDecision.ACCEPTED
    )


def test_proposal_version_conflict_keeps_pending() -> None:
    """采纳提案遇版本冲突时应失败且保持 PENDING。"""
    original = make_proposal()
    with pytest.raises(DomainError) as exc_info:
        original.transition(ProposalDecision.ACCEPTED, current_version_id="version-2")

    assert_domain_error(exc_info, "proposal_version_conflict")
    assert original.decision is ProposalDecision.PENDING


def test_usage_reserved_to_settled() -> None:
    """RESERVED 用量可迁移到 SETTLED。"""
    original = make_usage()
    changed = original.transition(UsageStatus.SETTLED)

    assert changed.status is UsageStatus.SETTLED
    assert original.status is UsageStatus.RESERVED


def test_usage_reserved_to_released() -> None:
    """RESERVED 用量可迁移到 RELEASED。"""
    original = make_usage()
    changed = original.transition(UsageStatus.RELEASED)

    assert changed.status is UsageStatus.RELEASED
    assert original.status is UsageStatus.RESERVED


def test_usage_settled_to_released_is_rejected_and_keeps_state() -> None:
    """SETTLED 不可迁移到 RELEASED，失败后保留状态。"""
    original = make_usage(UsageStatus.SETTLED)
    with pytest.raises(DomainError) as exc_info:
        original.transition(UsageStatus.RELEASED)

    assert_domain_error(exc_info, "invalid_usage_transition")
    assert original.status is UsageStatus.SETTLED


def test_usage_released_to_settled_is_rejected_and_keeps_state() -> None:
    """RELEASED 不可迁移到 SETTLED，失败后保留状态。"""
    original = make_usage(UsageStatus.RELEASED)
    with pytest.raises(DomainError) as exc_info:
        original.transition(UsageStatus.SETTLED)

    assert_domain_error(exc_info, "invalid_usage_transition")
    assert original.status is UsageStatus.RELEASED


def test_proposal_terminal_same_value_transition_is_rejected() -> None:
    """提案终态同值调用也不是合法迁移。"""
    original = make_proposal(ProposalDecision.ACCEPTED)
    with pytest.raises(DomainError) as exc_info:
        original.transition(ProposalDecision.ACCEPTED, current_version_id="version-1")

    assert_domain_error(exc_info, "invalid_proposal_transition")
    assert original.decision is ProposalDecision.ACCEPTED


def test_usage_terminal_same_value_transition_is_rejected() -> None:
    """用量终态同值调用也不是合法迁移。"""
    original = make_usage(UsageStatus.SETTLED)
    with pytest.raises(DomainError) as exc_info:
        original.transition(UsageStatus.SETTLED)

    assert_domain_error(exc_info, "invalid_usage_transition")
    assert original.status is UsageStatus.SETTLED


def test_usage_entity_preserves_request_id() -> None:
    """领域事件只保留 request_id，持久化幂等留给卡03。"""
    event = make_usage()

    assert event.request_id == "request-1"


def test_pipeline_steps_have_stable_order() -> None:
    """两条流水线步骤应按架构顺序且全局唯一。"""
    assert [step.value for step in PipelineStep] == [
        "COLLECT",
        "TRANSCRIPT",
        "ANALYZE",
        "EXTRACT",
        "NORMALIZE",
        "AGGREGATE",
        "CANDIDATE_GEN",
    ]


def test_invalid_job_transition_keeps_original_state() -> None:
    """任务非法迁移应失败且不改变原对象。"""
    original = JobRun(id="job-1", state=JobState.SUCCESS)
    with pytest.raises(DomainError) as exc_info:
        original.transition(JobState.RUNNING)

    assert_domain_error(exc_info, "invalid_job_state_transition")
    assert original.state is JobState.SUCCESS
