"""卡12冻结HTTP请求与响应DTO；所有出网字段均显式声明。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services.auth import MAX_PASSWORD_CODEPOINTS


class RequestModel(BaseModel):
    """拒绝未声明字段，避免客户端身份或审核人静默进入业务层。"""

    model_config = ConfigDict(extra="forbid")


class ResponseModel(BaseModel):
    """只允许由逐字段映射提供响应，不启用ORM属性读取。"""

    model_config = ConfigDict(extra="forbid")


class ErrorBody(ResponseModel):
    """统一错误主体。"""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(ResponseModel):
    """统一错误响应外壳。"""

    error: ErrorBody


class CredentialsRequest(RequestModel):
    """邮箱密码注册或登录请求。"""

    email: str
    password: str = Field(max_length=MAX_PASSWORD_CODEPOINTS)


class PasswordChangeRequest(RequestModel):
    """自助改密请求：恰好两项密码，入口上限128个Unicode code point。"""

    current_password: str = Field(max_length=MAX_PASSWORD_CODEPOINTS)
    new_password: str = Field(max_length=MAX_PASSWORD_CODEPOINTS)


class UserPublic(ResponseModel):
    """不含密码、撤销版本与配额内部字段的用户。"""

    id: str
    email: str
    role: str


class AuthResponse(ResponseModel):
    """注册或登录成功响应。"""

    user: UserPublic


class CurrentUserResponse(UserPublic):
    """当前用户及服务端配额开关。"""

    quota_enabled: bool
    quota_policy_key: str | None


class ManagedUserResponse(ResponseModel):
    """管理员列表与变更只返回五个脱敏用户字段。"""

    id: str
    email: str
    role: Literal["USER", "ADMIN"]
    status: Literal["enabled", "disabled"]
    created_at: datetime


class UserPageResponse(ResponseModel):
    """稳定游标用户页。"""

    items: list[ManagedUserResponse]
    next_cursor: str | None


class UserPatchRequest(RequestModel):
    """携带旧角色/状态并且只允许修改一个管理字段。"""

    expected_role: Literal["USER", "ADMIN"]
    expected_status: Literal["enabled", "disabled"]
    role: Literal["USER", "ADMIN"] | None = None
    status: Literal["enabled", "disabled"] | None = None

    @model_validator(mode="after")
    def require_exactly_one_change(self) -> UserPatchRequest:
        """拒绝零字段或同时修改角色和状态的请求。"""
        if (self.role is None) == (self.status is None):
            raise ValueError("invalid_auth_request")
        return self


class GuestBootstrapResponse(ResponseModel):
    """游客设备建档后的公开次数投影。"""

    guest_id: str
    limit: int
    used: int
    reserved: int
    remaining: int


class GuestQuotaResponse(ResponseModel):
    """游客当前次数和注册提示。"""

    limit: int
    used: int
    reserved: int
    remaining: int
    registration_required: bool


class UsageResponse(ResponseModel):
    """可信主体聚合用量。"""

    request_count: int
    input_tokens: int
    output_tokens: int
    estimated_cost: float
    quota_enabled: bool


class CollectionRequest(RequestModel):
    """链接或关键词采集任务受理请求。"""

    mode: Literal["url", "keyword"]
    value: str
    comment_limit: int = Field(ge=0)
    max_videos: int | None = Field(default=None, ge=1)


class DailyCollectionRequest(RequestModel):
    """人工每日采集任务受理请求。"""

    business_date: date
    keywords: tuple[str, ...]
    max_videos_per_keyword: int = Field(ge=1)
    trigger: Literal["MANUAL"] = "MANUAL"


class WeeklyLexiconRequest(RequestModel):
    """周词库任务受理请求。"""

    week_start: datetime
    week_end: datetime
    pipeline_version: str = "lexicon-v1"
    force_retry_failed: bool = False


class AnalysisRequest(RequestModel):
    """案例重新分析受理请求。"""

    expected_revision: int = Field(ge=1)


class AcceptedJobResponse(ResponseModel):
    """真正异步任务的固定202响应。"""

    job_id: str
    status: Literal["QUEUED"] = "QUEUED"
    replayed: bool
    accepted_at: datetime


class JobStepView(ResponseModel):
    """脱敏任务步骤。"""

    name: str
    state: str
    attempt: int
    started_at: datetime | None
    finished_at: datetime | None


class PublicJobError(ResponseModel):
    """任务失败公开错误，不含error_detail。"""

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class JobView(ResponseModel):
    """权威持久任务状态投影。"""

    job_id: str
    job_type: str
    state: str
    attempt: int
    scheduled_for: datetime
    started_at: datetime | None
    finished_at: datetime | None
    steps: tuple[JobStepView, ...]
    error: PublicJobError | None


class JobInputItem(ResponseModel):
    """周任务输入定位，不含input_json与错误原文。"""

    input_id: str
    case_id: str
    case_revision_id: str
    analysis_id: str
    input_hash: str
    status: str
    error_code: str | None


class JobInputPage(ResponseModel):
    """周任务输入分页。"""

    items: tuple[JobInputItem, ...]
    next_cursor: str | None


class EvidenceCase(ResponseModel):
    """候选证据定位，不含摘录原文。"""

    case_id: str
    title: str
    evidence_ids: tuple[str, ...]


class CandidateItem(ResponseModel):
    """候选审核列表项。"""

    candidate_id: str
    statistics_set_id: str
    proposed_name: str
    aliases: tuple[str, ...]
    four_week_documents: int
    weekly_documents: tuple[int, ...]
    active_weeks: int
    evidence_cases: tuple[EvidenceCase, ...]


class CandidatePage(ResponseModel):
    """候选审核分页。"""

    items: tuple[CandidateItem, ...]
    next_cursor: str | None


class CandidateReviewItem(RequestModel):
    """单个候选终决；审核人始终由可信ADMIN注入。"""

    candidate_id: str
    decision: Literal["APPROVE", "REJECT"]
    reason: str
    expected_statistics_set_id: str


class CandidateReviewsRequest(RequestModel):
    """逐候选短事务的批量审核请求。"""

    reviews: tuple[CandidateReviewItem, ...] = Field(min_length=1, max_length=20)


class CandidateReviewResult(ResponseModel):
    """单项审核结果或统一错误。"""

    candidate_id: str
    status: str | None
    statistics_set_id: str
    term_id: str | None
    error: ErrorBody | None


class CandidateReviewsResponse(ResponseModel):
    """批量审核逐项结果。"""

    results: tuple[CandidateReviewResult, ...]


class CaseListItem(ResponseModel):
    """案例列表安全字段。"""

    id: str
    title: str
    platform: str
    collected_at: datetime
    terms: tuple[str, ...]
    views: int | None
    likes: int | None
    revision: int
    analysis_version: int | None
    duplicate_of_id: str | None


class CasePage(ResponseModel):
    """案例搜索分页。"""

    items: tuple[CaseListItem, ...]
    next_cursor: str | None
    total: int


class CaseDetail(ResponseModel):
    """案例详情不返回外部字幕或评论原文。"""

    id: str
    title: str
    platform: str
    tags: tuple[str, ...]
    visible: bool
    revision: int
    current_analysis_id: str | None
    analysis_stale: bool
    transcript_available: bool
    transcript_source: str | None
    duplicate_of_id: str | None


class CaseFields(RequestModel):
    """案例允许修订的七个业务字段。"""

    title: str | None = None
    tags: tuple[str, ...] | None = None
    transcript: str | None = None
    description: str | None = None
    published_at: datetime | None = None
    views: int | None = Field(default=None, ge=0)
    likes: int | None = Field(default=None, ge=0)


class CasePatchRequest(RequestModel):
    """带乐观锁与审计原因的案例修订。"""

    expected_revision: int = Field(ge=1)
    fields: CaseFields
    reason: str


class CaseVisibilityRequest(RequestModel):
    """案例隐藏或恢复可见性请求。"""

    expected_revision: int = Field(ge=1)
    visible: bool
    reason: str


class CaseDeleteRequest(RequestModel):
    """案例软删除请求。"""

    expected_revision: int = Field(ge=1)
    reason: str


class CaseRestoreRequest(RequestModel):
    """案例恢复请求。"""

    expected_revision: int = Field(ge=1)


class CaseMutation(ResponseModel):
    """案例状态变更后的安全投影。"""

    id: str
    revision: int
    visible: bool
    deleted_at: datetime | None
    analysis_stale: bool


class DuplicateItem(ResponseModel):
    """案例重复关系。"""

    case_id: str
    match: str
    score: float


class DuplicatePage(ResponseModel):
    """案例重复关系集合。"""

    items: tuple[DuplicateItem, ...]


class SessionCreateRequest(RequestModel):
    """创建会话请求。"""

    title: str


class SessionCreated(ResponseModel):
    """新会话及其初始剧本ID。"""

    id: str
    title: str
    script_id: str
    revision: int


class SessionListItem(ResponseModel):
    """注册用户会话侧栏项。"""

    id: str
    title: str
    updated_at: datetime


class SessionPage(ResponseModel):
    """会话分页。"""

    items: tuple[SessionListItem, ...]
    next_cursor: str | None


class SessionRenameRequest(RequestModel):
    """会话重命名请求。"""

    title: str
    expected_revision: int = Field(ge=1)


class SessionDeleteRequest(RequestModel):
    """会话软删除请求。"""

    expected_revision: int = Field(ge=1)


class SessionMutation(ResponseModel):
    """会话写操作结果。"""

    id: str
    title: str
    revision: int


class ScriptCurrent(ResponseModel):
    """会话详情中的当前剧本。"""

    id: str
    current_version_id: str | None
    last_ai_version_id: str | None
    content: str


class SessionDetail(ResponseModel):
    """自有会话、当前剧本与待决提案。"""

    id: str
    title: str
    revision: int
    script: ScriptCurrent | None
    pending_proposals: tuple[str, ...]
    selected_scoring_run_id: str | None = None
    confirmed_direction: dict[str, object] | None = None


class MessageItem(ResponseModel):
    """只有资源所有者可见的消息。"""

    id: str
    role: str
    content: str
    sequence_no: int
    created_at: datetime


class MessagePage(ResponseModel):
    """消息分页。"""

    items: tuple[MessageItem, ...]
    next_cursor: str | None


class TrendRequest(RequestModel):
    """热点推荐请求。"""

    user_direction: str
    category_id: str | None = None
    editor_version_id: str | None = None


class ConfirmDirectionRequest(RequestModel):
    """确认热点方向请求。"""

    proposal_id: str
    expected_version_id: str
    category_id: str
    user_direction: str


class ConfirmedDirectionResponse(ResponseModel):
    """会话已确认方向的公开投影。"""

    schema_version: str
    category_id: str
    category_name: str
    user_direction: str
    evidence_case_ids: tuple[str, ...]
    trend_input_hash: str
    confirmed_at: datetime
    selected_scoring_run_id: str | None


class CreativeMessageRequest(RequestModel):
    """剧本共创消息请求。"""

    message: str
    script_id: str
    editor_version_id: str
    scoring_run_id: str


class DraftRequest(RequestModel):
    """保存用户完整草稿请求。"""

    expected_version_id: str
    content: str


class ScriptMutation(ResponseModel):
    """剧本版本追加结果。"""

    version_id: str
    origin: str
    diff_from_previous: str
    diff_from_last_ai: str
    last_ai_version_id: str | None


class ScriptVersionItem(ResponseModel):
    """剧本历史安全投影。"""

    version_id: str
    origin: str
    content_hash: str
    created_at: datetime


class ScriptVersionPage(ResponseModel):
    """剧本版本集合。"""

    items: tuple[ScriptVersionItem, ...]


class ProposalView(ResponseModel):
    """自有提案公开投影。"""

    proposal_id: str
    based_on_version_id: str
    status: str
    content: str
    diff: str
    created_at: datetime | None


class ProposalPage(ResponseModel):
    """自有提案集合。"""

    items: tuple[ProposalView, ...]


class ProposalDecisionRequest(RequestModel):
    """提案采纳或拒绝请求。"""

    decision: Literal["ACCEPT", "REJECT"]
    expected_version_id: str


class ProposalDecisionResponse(ResponseModel):
    """提案终决后的当前版本指针。"""

    proposal_id: str
    status: str
    current_version_id: str | None
    last_ai_version_id: str | None


class TrendRecommendationResponse(ResponseModel):
    """热点推荐允许返回的JSON投影。"""

    session_id: str
    window_start: datetime
    window_end: datetime
    candidates: tuple[dict[str, Any], ...]
    assistant_text: str
    proposal: ProposalView
    replayed: bool


class CreativeTurn(ResponseModel):
    """同步共创轮次公开投影。"""

    message_id: str
    assistant_text: str
    detected_user_edits: dict[str, Any]
    selected_psychology: tuple[dict[str, Any], ...]
    proposal: ProposalView
    evidence_case_ids: tuple[str, ...]
    replayed: bool
