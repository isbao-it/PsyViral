"""卡01领域对象、不变量与序列化测试。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.domain.entities import (
    CaseFlag,
    ContributionSetStatus,
    LexiconCandidateStatus,
    MessageRole,
    PrincipalType,
    PsychTerm,
    Role,
    ScriptOrigin,
    SessionOwner,
    StatisticsSetStatus,
    TermStatus,
    UsagePrincipal,
    JobStepResult,
    JobState,
    PipelineStep,
)

UTC_TIME = datetime(2026, 9, 7, 4, 30, tzinfo=UTC)


def test_job_step_result_checkpoint_defaults_to_none() -> None:
    """旧式步骤结果构造仍可省略checkpoint。"""
    result = JobStepResult(job_id="job", step=PipelineStep.COLLECT, state=JobState.SUCCESS)

    assert result.checkpoint is None


def error_code(exc_info: pytest.ExceptionInfo[ValidationError]) -> str:
    """从 Pydantic 错误上下文提取稳定领域错误码。"""
    error = exc_info.value.errors()[0]["ctx"]["error"]
    return error.code


def make_term(**overrides: object) -> PsychTerm:
    """构造包含全部字段的正式词测试对象。"""
    values = {
        "id": "term-1",
        "canonical_name": "好奇心",
        "normalized_name": "好奇心",
        "definition": "通过信息缺口推动注意与行动。",
        "status": TermStatus.ACTIVE,
        "source": "SEED",
        "cluster_id": "cluster-1",
        "approved_at": UTC_TIME,
        "approved_by": "user-1",
        "created_at": UTC_TIME,
    }
    values.update(overrides)
    return PsychTerm(**values)


def test_term_json_round_trip_preserves_fields_and_utc_datetime() -> None:
    """正式词经 JSON 模式序列化后应逐字段无损回读。"""
    original = make_term()

    restored = PsychTerm.model_validate(original.model_dump(mode="json"))

    assert restored.id == original.id
    assert restored.canonical_name == original.canonical_name
    assert restored.normalized_name == original.normalized_name
    assert restored.definition == original.definition
    assert restored.status == original.status
    assert restored.source == original.source
    assert restored.cluster_id == original.cluster_id
    assert restored.approved_by == original.approved_by
    assert restored.approved_at is not None
    assert original.approved_at is not None
    assert restored.approved_at.astimezone(UTC) == original.approved_at.astimezone(UTC)
    assert restored.created_at.astimezone(UTC) == original.created_at.astimezone(UTC)


def test_active_term_requires_approved_at() -> None:
    """ACTIVE 正式词缺批准时间时应返回稳定错误码。"""
    with pytest.raises(ValidationError) as exc_info:
        make_term(approved_at=None)

    assert error_code(exc_info) == "active_term_requires_approval"


def test_active_term_requires_approved_by() -> None:
    """ACTIVE 正式词缺批准人时应返回稳定错误码。"""
    with pytest.raises(ValidationError) as exc_info:
        make_term(approved_by=None)

    assert error_code(exc_info) == "active_term_requires_approval"


def test_non_active_term_does_not_require_approval() -> None:
    """非 ACTIVE 正式词不应被批准信息规则误伤。"""
    term = make_term(status=TermStatus.CANDIDATE, approved_at=None, approved_by=None)

    assert term.status is TermStatus.CANDIDATE


def test_lexicon_candidate_status_is_distinct_from_term_status() -> None:
    """审核候选状态与正式词状态必须使用不同枚举。"""
    assert LexiconCandidateStatus.PENDING not in set(TermStatus)
    assert TermStatus.CANDIDATE not in set(LexiconCandidateStatus)


def test_session_owner_accepts_user_only() -> None:
    """会话所有者可以只绑定注册用户。"""
    owner = SessionOwner(user_id="user-1")

    assert owner.user_id == "user-1"
    assert owner.guest_device_id is None


def test_session_owner_accepts_guest_only() -> None:
    """会话所有者可以只绑定游客设备。"""
    owner = SessionOwner(guest_device_id="guest-1")

    assert owner.user_id is None
    assert owner.guest_device_id == "guest-1"


def test_session_owner_rejects_both() -> None:
    """会话同时绑定用户和游客设备时应失败。"""
    with pytest.raises(ValidationError) as exc_info:
        SessionOwner(user_id="user-1", guest_device_id="guest-1")

    assert error_code(exc_info) == "session_owner_exactly_one"


def test_session_owner_rejects_neither() -> None:
    """会话未绑定任何所有者时应失败。"""
    with pytest.raises(ValidationError) as exc_info:
        SessionOwner()

    assert error_code(exc_info) == "session_owner_exactly_one"


def test_deleted_case_must_not_be_visible() -> None:
    """已软删案例仍可见时应返回稳定错误码。"""
    with pytest.raises(ValidationError) as exc_info:
        CaseFlag(visible=True, deleted_at=UTC_TIME, hidden_reason="重复样本")

    assert error_code(exc_info) == "deleted_case_must_be_hidden"


def test_hidden_or_soft_deleted_case_is_valid() -> None:
    """隐藏案例与不可见的软删案例都应合法。"""
    hidden = CaseFlag(visible=False, hidden_reason="低质量")
    deleted = CaseFlag(visible=False, deleted_at=UTC_TIME, hidden_reason="重复样本")

    assert hidden.deleted_at is None
    assert deleted.deleted_at == UTC_TIME


def test_naive_datetime_is_rejected() -> None:
    """不带时区的领域时间应被拒绝。"""
    with pytest.raises(ValidationError) as exc_info:
        make_term(created_at=datetime(2026, 9, 7, 4, 30))

    assert error_code(exc_info) == "datetime_must_be_utc"


def test_non_utc_datetime_is_rejected() -> None:
    """带非零偏移量的领域时间也应被拒绝。"""
    china_tz = timezone(timedelta(hours=8))
    with pytest.raises(ValidationError) as exc_info:
        make_term(created_at=datetime(2026, 9, 7, 12, 30, tzinfo=china_tz))

    assert error_code(exc_info) == "datetime_must_be_utc"


def test_principal_type_values_are_stable() -> None:
    """用量主体枚举值应与架构约定完全一致。"""
    assert [item.value for item in PrincipalType] == ["USER", "GUEST", "SYSTEM"]
    assert [item.value for item in Role] == ["USER", "ADMIN"]
    assert [item.value for item in MessageRole] == ["USER", "ASSISTANT", "SYSTEM"]


def test_script_origin_values_are_stable() -> None:
    """剧本版本来源枚举值应与持久化约定完全一致。"""
    assert [item.value for item in ScriptOrigin] == ["INITIAL", "USER_EDIT", "AI_ACCEPT"]


def test_card03_set_status_values_are_stable() -> None:
    """卡03新增的贡献与统计集合状态不得复用任务状态。"""
    assert [item.value for item in ContributionSetStatus] == ["BUILDING", "READY"]
    assert [item.value for item in StatisticsSetStatus] == ["BUILDING", "PUBLISHED"]


@pytest.mark.parametrize(
    ("principal_type", "user_id", "guest_device_id"),
    [
        (PrincipalType.USER, "u1", None),
        (PrincipalType.GUEST, None, "g1"),
        (PrincipalType.SYSTEM, None, None),
    ],
)
def test_usage_principal_accepts_only_matching_identity(
    principal_type: PrincipalType,
    user_id: str | None,
    guest_device_id: str | None,
) -> None:
    """可信用量主体只接受三种批准真值组合。"""
    principal = UsagePrincipal(
        principal_type=principal_type,
        user_id=user_id,
        guest_device_id=guest_device_id,
    )

    assert principal.principal_type is principal_type


@pytest.mark.parametrize(
    ("principal_type", "user_id", "guest_device_id"),
    [
        (PrincipalType.USER, None, None),
        (PrincipalType.USER, "u1", "g1"),
        (PrincipalType.GUEST, None, None),
        (PrincipalType.GUEST, "u1", "g1"),
        (PrincipalType.SYSTEM, "u1", None),
        (PrincipalType.SYSTEM, None, "g1"),
    ],
)
def test_usage_principal_rejects_mismatched_identity(
    principal_type: PrincipalType,
    user_id: str | None,
    guest_device_id: str | None,
) -> None:
    """主体类型与真实ID不匹配时返回稳定错误码。"""
    with pytest.raises(ValidationError) as exc_info:
        UsagePrincipal(
            principal_type=principal_type,
            user_id=user_id,
            guest_device_id=guest_device_id,
        )

    assert error_code(exc_info) == "principal_mismatch"
