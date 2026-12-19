"""卡01领域对象、枚举与纯内存状态迁移。"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


class DomainError(ValueError):
    """携带稳定错误码的领域错误。"""

    def __init__(self, code: str) -> None:
        """创建可供上层稳定分类的领域错误。

        Args:
            code: 不随自然语言说明变化的错误码。
        """
        self.code = code
        super().__init__(code)


class TermStatus(StrEnum):
    """正式心理词记录自身的状态。"""

    CANDIDATE = "CANDIDATE"
    ACTIVE = "ACTIVE"
    REJECTED = "REJECTED"
    MERGED = "MERGED"


class LexiconCandidateStatus(StrEnum):
    """词库审核候选的生命周期状态。"""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    OBSERVING = "OBSERVING"


class ContributionSetStatus(StrEnum):
    """完整贡献集合的构建与就绪状态。"""

    BUILDING = "BUILDING"
    READY = "READY"


class StatisticsSetStatus(StrEnum):
    """四周统计集合的构建与发布状态。"""

    BUILDING = "BUILDING"
    PUBLISHED = "PUBLISHED"


class ProposalDecision(StrEnum):
    """AI 提案的审核决策状态。"""

    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class ProposalTerminalDecision(StrEnum):
    """表示用户或系统可以提交的提案终态。"""

    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class UsageStatus(StrEnum):
    """用量事件的预占与结算状态。"""

    RESERVED = "RESERVED"
    SETTLED = "SETTLED"
    RELEASED = "RELEASED"


class PrincipalType(StrEnum):
    """用量事件归属的可信主体类型。"""

    USER = "USER"
    GUEST = "GUEST"
    SYSTEM = "SYSTEM"


class QuotaDimension(StrEnum):
    """表示服务端配额判定涉及的独立额度维度。"""

    REQUEST_COUNT = "REQUEST_COUNT"
    TOKEN = "TOKEN"


class QuotaRejectReason(StrEnum):
    """表示配额策略可以稳定返回的拒绝原因。"""

    REQUEST_COUNT_EXCEEDED = "REQUEST_COUNT_EXCEEDED"
    TOKEN_BUDGET_EXCEEDED = "TOKEN_BUDGET_EXCEEDED"


class ScriptOrigin(StrEnum):
    """剧本版本的生成来源。"""

    INITIAL = "INITIAL"
    USER_EDIT = "USER_EDIT"
    AI_ACCEPT = "AI_ACCEPT"


class Role(StrEnum):
    """注册用户的权限角色。"""

    USER = "USER"
    ADMIN = "ADMIN"


class UserStatus(StrEnum):
    """管理员入口允许写入的用户状态。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


class MessageRole(StrEnum):
    """聊天消息的发言角色。"""

    USER = "USER"
    ASSISTANT = "ASSISTANT"
    SYSTEM = "SYSTEM"


class PipelineStep(StrEnum):
    """采集线与周批线按执行顺序排列的全局步骤。"""

    COLLECT = "COLLECT"
    TRANSCRIPT = "TRANSCRIPT"
    ANALYZE = "ANALYZE"
    EXTRACT = "EXTRACT"
    NORMALIZE = "NORMALIZE"
    AGGREGATE = "AGGREGATE"
    CANDIDATE_GEN = "CANDIDATE_GEN"


class JobState(StrEnum):
    """后台任务及步骤的执行状态。"""

    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    RESUMED = "RESUMED"


def _validate_utc(value: object) -> object:
    """拒绝不带时区或带非零偏移量的领域时间。

    Args:
        value: Pydantic 正在校验的单个字段值。

    Returns:
        已通过 UTC 约束的原值。

    Raises:
        DomainError: 值为非 UTC 的 datetime。
    """
    if isinstance(value, datetime) and (value.tzinfo is None or value.utcoffset() != timedelta(0)):
        raise DomainError("datetime_must_be_utc")
    return value


class DomainModel(BaseModel):
    """为领域 DTO 统一提供不可变对象和 UTC 时间校验。"""

    model_config = ConfigDict(frozen=True)

    @field_validator("*", mode="after")
    @classmethod
    def validate_datetime_fields(cls, value: object) -> object:
        """确保模型中的直接 datetime 字段统一使用 UTC。

        Args:
            value: 已完成字段类型解析的值。

        Returns:
            通过校验的原字段值。
        """
        return _validate_utc(value)


class UserCreate(DomainModel):
    """承载身份仓储创建注册用户所需的服务端可信字段。"""

    id: str
    normalized_email: str
    password_hash: str
    quota_enabled: bool
    quota_policy_key: str | None = None


class ManagedUser(DomainModel):
    """表示管理员可查看且不含身份秘密的用户投影。"""

    id: str
    normalized_email: str
    role: Role
    status: UserStatus
    created_at: datetime


class UserListQuery(DomainModel):
    """承载稳定游标分页与角色、状态过滤条件。"""

    cursor: str | None = Field(default=None, min_length=1)
    limit: int = Field(default=20, ge=1, le=100)
    role: Role | None = None
    status: UserStatus | None = None


class ManagedUserPage(DomainModel):
    """返回一页脱敏用户及下一页游标。"""

    items: tuple[ManagedUser, ...]
    next_cursor: str | None


class AdminBootstrapResult(DomainModel):
    """说明管理员引导实际创建或改变了哪些状态。"""

    user: ManagedUser
    created: bool
    role_changed: bool
    status_changed: bool
    password_reset: bool


class UserAuthRecord(DomainModel):
    """提供身份服务内部验密、撤销与实时角色检查所需的完整用户投影。"""

    id: str
    normalized_email: str
    password_hash: str
    role: Role
    status: str
    token_version: int
    quota_enabled: bool
    quota_policy_key: str | None
    created_at: datetime


class UserIdentity(DomainModel):
    """表示可返回给调用方且不含秘密或配额内部字段的用户身份。"""

    id: str
    normalized_email: str
    role: Role


class GuestDeviceCreate(DomainModel):
    """承载身份仓储创建游客设备所需的服务端可信字段。"""

    id: str
    fingerprint_hmac: str
    total_limit: int
    policy_version: str


class GuestDeviceRecord(DomainModel):
    """提供游客认证与计量衔接所需的完整设备投影。"""

    id: str
    fingerprint_hmac: str
    used_count: int
    reserved_count: int
    total_limit: int
    policy_version: str
    created_at: datetime
    last_seen_at: datetime


class AccessTokenClaims(DomainModel):
    """冻结访问令牌仅允许携带的六项声明。"""

    sub: str
    token_version: int
    iss: str
    aud: str
    iat: datetime
    exp: datetime


class GuestCredentialClaims(DomainModel):
    """冻结无自动过期游客凭证的设备绑定声明。"""

    device_id: str
    fingerprint_hmac: str
    iss: str
    aud: str
    iat: datetime


class PsychTerm(DomainModel):
    """表示可在正式词表中持久化的心理词。"""

    id: str
    canonical_name: str
    normalized_name: str
    definition: str
    status: TermStatus
    source: str
    cluster_id: str | None = None
    approved_at: datetime | None = None
    approved_by: str | None = None
    created_at: datetime

    @model_validator(mode="after")
    def require_active_approval(self) -> PsychTerm:
        """阻止未经人工批准的 ACTIVE 正式词进入领域层。

        Returns:
            满足批准信息约束的当前正式词。

        Raises:
            DomainError: ACTIVE 词缺少批准时间或批准人。
        """
        if self.status is TermStatus.ACTIVE and (
            self.approved_at is None or self.approved_by is None
        ):
            raise DomainError("active_term_requires_approval")
        return self


class LexiconCandidate(DomainModel):
    """表示等待人工终审的词库候选。"""

    id: str
    run_id: str
    cluster_id: str
    proposed_name: str
    four_week_occurrences: int
    four_week_documents: int
    active_weeks: int
    stability_score: float
    statistics_set_id: str
    supersedes_candidate_id: str | None = None
    status: LexiconCandidateStatus = LexiconCandidateStatus.PENDING
    created_at: datetime


class SessionOwner(DomainModel):
    """表示会话恰好归一个注册用户或游客设备所有。"""

    user_id: str | None = None
    guest_device_id: str | None = None

    @model_validator(mode="after")
    def require_exactly_one_owner(self) -> SessionOwner:
        """校验用户与游客设备标识恰好存在一个。

        Returns:
            所有权唯一的当前对象。

        Raises:
            DomainError: 两个标识同时存在或同时为空。
        """
        if (self.user_id is None) == (self.guest_device_id is None):
            raise DomainError("session_owner_exactly_one")
        return self


class AIProposal(DomainModel):
    """表示带基线版本和纯内存决策状态的 AI 提案。"""

    id: str
    script_id: str
    session_id: str
    based_on_version_id: str
    content: str
    decision: ProposalDecision = ProposalDecision.PENDING
    unified_diff: str = ""
    created_at: datetime | None = None
    decided_at: datetime | None = None

    def transition(
        self,
        target: ProposalDecision,
        current_version_id: str | None = None,
    ) -> AIProposal:
        """从 PENDING 返回一个新的终态提案对象。

        Args:
            target: 要进入的终态。
            current_version_id: 采纳时由服务端提供的当前剧本版本。

        Returns:
            状态已改变的新提案，原对象保持不变。

        Raises:
            DomainError: 当前状态不可迁移、目标非法或采纳版本冲突。
        """
        terminal_states = {
            ProposalDecision.ACCEPTED,
            ProposalDecision.REJECTED,
            ProposalDecision.SUPERSEDED,
        }
        if self.decision is not ProposalDecision.PENDING or target not in terminal_states:
            raise DomainError("invalid_proposal_transition")
        if target is ProposalDecision.ACCEPTED and current_version_id != self.based_on_version_id:
            raise DomainError("proposal_version_conflict")
        return self.model_copy(update={"decision": target})


class ScriptDocument(DomainModel):
    """表示剧本文档当前指针及所属会话。"""

    id: str
    session_id: str
    title: str
    current_version_id: str | None
    last_ai_version_id: str | None
    created_at: datetime
    updated_at: datetime


class ScriptVersion(DomainModel):
    """表示只追加的单个剧本版本。"""

    id: str
    script_id: str
    version_no: int
    base_version_id: str | None
    origin: ScriptOrigin
    content: str
    unified_diff: str
    content_hash: str
    created_at: datetime


class ProposalDecisionRecord(DomainModel):
    """表示提案唯一终决的只读审计记录。"""

    id: str
    proposal_id: str
    decision: ProposalDecision
    expected_version_id: str
    resulting_version_id: str | None
    created_at: datetime


class CreateInitialScriptCommand(DomainModel):
    """携带原子创建文档与初始版本所需字段。"""

    script_id: str
    session_id: str
    owner: SessionOwner
    title: str
    version_id: str
    content: str
    content_hash: str
    created_at: datetime


class AppendUserEditCommand(DomainModel):
    """携带按当前指针追加用户版本所需字段。"""

    script_id: str
    owner: SessionOwner
    expected_version_id: str
    new_version_id: str
    content: str
    unified_diff: str
    content_hash: str
    created_at: datetime


class DecideProposalCommand(DomainModel):
    """携带一次不可逆提案终决及可选采纳版本材料。"""

    proposal_id: str
    owner: SessionOwner
    target: ProposalTerminalDecision
    expected_version_id: str
    new_version_id: str | None
    unified_diff: str | None
    content_hash: str | None
    decided_at: datetime

    @model_validator(mode="after")
    def require_accept_materials_only_for_accept(self) -> DecideProposalCommand:
        """确保只有采纳命令携带完整的新版本材料。"""
        materials = (self.new_version_id, self.unified_diff, self.content_hash)
        if self.target is ProposalTerminalDecision.ACCEPTED:
            if any(value is None for value in materials):
                raise DomainError("invalid_proposal_transition")
        elif any(value is not None for value in materials):
            raise DomainError("invalid_proposal_transition")
        return self


class ScriptMutationResult(DomainModel):
    """返回文档、当前版本及同事务淘汰结果。"""

    document: ScriptDocument
    version: ScriptVersion
    appended: bool
    superseded_proposals: tuple[AIProposal, ...]


class ProposalDecisionResult(DomainModel):
    """返回提案终决后的聚合投影。"""

    proposal: AIProposal
    decision: ProposalDecisionRecord
    document: ScriptDocument
    resulting_version: ScriptVersion | None
    superseded_proposals: tuple[AIProposal, ...]


class LineChange(DomainModel):
    """表示一个0基半开的行级变更块。"""

    tag: Literal["replace", "delete", "insert"]
    old_start: int
    old_end: int
    new_start: int
    new_end: int
    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]


class InlineChange(DomainModel):
    """表示一个0基半开的字符级变更片段。"""

    tag: Literal["replace", "delete", "insert"]
    old_line: int | None
    new_line: int | None
    old_start: int | None
    old_end: int | None
    new_start: int | None
    new_end: int | None
    old_text: str
    new_text: str


class DiffResult(DomainModel):
    """返回稳定unified文本、结构化差异及尾换行标志。"""

    unified_diff: str
    line_changes: tuple[LineChange, ...]
    inline_changes: tuple[InlineChange, ...]
    before_ends_with_newline: bool
    after_ends_with_newline: bool


class UsageEvent(DomainModel):
    """表示带幂等请求号的用量预占或结算事件。"""

    id: str
    principal_type: PrincipalType
    user_id: str | None = None
    guest_device_id: str | None = None
    session_id: str | None = None
    request_id: str
    status: UsageStatus = UsageStatus.RESERVED
    counted_requests: int
    reserved_tokens: int
    input_tokens: int
    output_tokens: int
    estimated_cost: float
    policy_version: str
    created_at: datetime

    def transition(self, target: UsageStatus) -> UsageEvent:
        """从 RESERVED 返回一个新的结算或释放事件。

        Args:
            target: 要进入的结算终态。

        Returns:
            状态已改变的新用量事件，原对象保持不变。

        Raises:
            DomainError: 当前状态或目标不符合用量状态机。
        """
        if self.status is not UsageStatus.RESERVED or target not in {
            UsageStatus.SETTLED,
            UsageStatus.RELEASED,
        }:
            raise DomainError("invalid_usage_transition")
        return self.model_copy(update={"status": target})


class CaseFlag(DomainModel):
    """表示案例可见、隐藏或软删除状态。"""

    visible: bool = True
    deleted_at: datetime | None = None
    hidden_reason: str | None = None

    @model_validator(mode="after")
    def require_deleted_case_hidden(self) -> CaseFlag:
        """确保软删除案例不会继续出现在有效数据路径。

        Returns:
            可见性与删除时间一致的当前对象。

        Raises:
            DomainError: 软删除案例仍标记为可见。
        """
        if self.deleted_at is not None and self.visible:
            raise DomainError("deleted_case_must_be_hidden")
        return self


class VideoCase(CaseFlag):
    """为案例仓储交换最小案例信息。"""

    id: str
    title: str
    revision: int = 1


class CaseCreateCommand(DomainModel):
    """携带创建案例所需的完整采集字段，初始状态由仓储固定。"""

    id: str
    platform: str
    external_id: str
    canonical_url: str
    title: str
    collected_at: datetime
    author: str | None = None
    description: str | None = None
    transcript: str | None = None
    transcript_source: str | None = None
    published_at: datetime | None = None
    views: int | None = None
    likes: int | None = None
    content_hash: str | None = None
    raw_metadata_json: str | None = None
    retention: str = "PERMANENT"
    duplicate_of_id: str | None = None


class CollectionPersistResult(DomainModel):
    """返回采集案例入库结果及自然键是否已存在。"""

    case_id: str
    duplicate: bool


class CaseDuplicateQuery(DomainModel):
    """携带已经规范化的案例去重字面值。"""

    platform: str
    external_id: str
    canonical_url: str
    content_hash: str | None = None


class CaseListQuery(DomainModel):
    """为可见案例列表查询传递最小筛选条件。"""

    search_text: str | None = None
    limit: int = 20
    offset: int = 0
    platform: str | None = None
    collected_from: datetime | None = None
    collected_before: datetime | None = None
    sort: Literal["collected_at_desc", "views_desc"] = "collected_at_desc"


class CaseRevisionPatch(DomainModel):
    """传递七个可修订业务字段及必需的审计原因和操作者。"""

    title: str | None = None
    tags: tuple[str, ...] | None = None
    transcript: str | None = None
    description: str | None = None
    published_at: datetime | None = None
    views: int | None = None
    likes: int | None = None
    reason: str
    actor_user_id: str


class AnalysisSource(DomainModel):
    """把不可信案例文本及其稳定定位交给分析Agent。"""

    kind: Literal["TRANSCRIPT_SEGMENT", "COMMENT", "METADATA"]
    source_id: str
    field: str
    value: str
    content_origin: Literal["UNTRUSTED_EXTERNAL"] = "UNTRUSTED_EXTERNAL"
    sanitization_version: Literal["external-text-nfkc-v1"] = "external-text-nfkc-v1"


class AnalysisTermOption(DomainModel):
    """表示本次分析允许选择的已批准ACTIVE心理词。"""

    term_id: str
    canonical_name: str
    definition: str


class AnalysisCategoryOption(DomainModel):
    """表示本次分析允许选择的启用内容分类。"""

    category_id: str
    name: str
    definition: str


class CaseAnalysisInput(DomainModel):
    """冻结一次案例分析所需的修订、证据与候选集合。"""

    case_id: str
    revision: int
    sources: tuple[AnalysisSource, ...]
    active_terms: tuple[AnalysisTermOption, ...]
    active_categories: tuple[AnalysisCategoryOption, ...]


class EvidenceRef(DomainModel):
    """只保存证据定位，不复制外部原文。"""

    kind: Literal["TRANSCRIPT_SEGMENT", "COMMENT", "METADATA"]
    source_id: str
    field: str


class AnalysisConclusion(DomainModel):
    """表示一条带置信度和可回指证据的分析结论。"""

    text: str
    confidence: float
    evidence: tuple[EvidenceRef, ...]


class AnalysisCategoryLabel(DomainModel):
    """表示分析从启用分类中选择的一个分类标签。"""

    category_id: str
    confidence: float
    evidence: tuple[EvidenceRef, ...]


class AnalysisTermLabel(DomainModel):
    """表示分析从正式词库中选择的一个心理词标签。"""

    term_id: str
    confidence: float
    evidence: tuple[EvidenceRef, ...]


class StructuredCaseAnalysis(DomainModel):
    """约束LLM返回的完整案例分析结构。"""

    summary: str
    conclusions: tuple[AnalysisConclusion, ...]
    categories: tuple[AnalysisCategoryLabel, ...]
    term_labels: tuple[AnalysisTermLabel, ...]


class AnalyzeCaseCommand(DomainModel):
    """携带案例分析的乐观锁、任务和外部幂等键。"""

    case_id: str
    expected_revision: int
    job_id: str
    idempotency_key: str


class CaseAnalysisResult(DomainModel):
    """返回已保存分析版本及当前指针切换结果。"""

    analysis_id: str
    case_id: str
    version_no: int
    source_case_revision: int
    input_hash: str
    current_analysis_id: str | None
    analysis_stale: bool
    replayed: bool


class WeeklyLexiconCommand(DomainModel):
    """携带一个UTC整周及失败续跑开关。"""

    week_start: datetime
    week_end: datetime
    pipeline_version: str = "lexicon-v1"
    force_retry_failed: bool = False

    def __init__(self, **data: object) -> None:
        """把命令字段校验失败转换为卡09冻结的稳定领域错误。"""
        for field_name in ("week_start", "week_end"):
            value = data.get(field_name)
            if isinstance(value, datetime):
                _validate_utc(value)
        try:
            super().__init__(**data)
        except ValidationError as error:
            raise DomainError("invalid_week_window") from error


class WeeklyLexiconRunRecord(DomainModel):
    """返回周批任务头、冻结输入及统计发布进度。"""

    job_id: str
    run_id: str
    state: JobState
    input_manifest_hash: str | None
    input_count: int | None
    input_failed_count: int
    statistics_set_id: str | None


class WeeklyInputItem(DomainModel):
    """表示周批manifest中一个不可变案例分析输入。"""

    id: str
    run_id: str
    case_id: str
    case_revision_id: str
    analysis_id: str
    input_json: str
    input_hash: str
    status: str
    error: str | None


class WeeklyInputManifest(DomainModel):
    """表示按稳定键排序并锁定的周批输入集合。"""

    run_id: str
    input_manifest_hash: str
    input_locked_at: datetime
    items: tuple[WeeklyInputItem, ...]


class WeeklyExtractionEvidence(DomainModel):
    """只保存周词提取证据定位，不复制证据原文。"""

    source_type: Literal["METADATA", "TRANSCRIPT", "COMMENT"]
    source_id: str
    field: str


class WeeklyExtractionItem(DomainModel):
    """表示LLM返回的一个表面心理词及其案例内次数。"""

    surface_form: str = Field(min_length=1)
    count: int = Field(ge=1)
    confidence: float = Field(ge=0.0, le=1.0, allow_inf_nan=False)
    evidence: tuple[WeeklyExtractionEvidence, ...] = Field(min_length=1)

    def __init__(self, **data: object) -> None:
        """把结构化提取项校验失败转换为稳定领域错误。"""
        try:
            super().__init__(**data)
        except ValidationError as error:
            raise DomainError("invalid_analysis_payload") from error


class WeeklyExtractionResponse(DomainModel):
    """约束一次案例周词提取的完整结构化响应。"""

    items: tuple[WeeklyExtractionItem, ...]


class WeeklyExtractionBatch(DomainModel):
    """携带一个冻结输入对应的原始提取批次。"""

    run_id: str
    input_item_id: str
    case_id: str
    model_call_id: str
    items: tuple[WeeklyExtractionItem, ...]


class TermClusterMemberUpsert(DomainModel):
    """携带一个词簇成员的规范值、合并依据和证据定位。"""

    surface_form: str
    normalized_form: str
    merge_method: str
    merge_confidence: float | None
    evidence_json: str


class TermClusterUpsert(DomainModel):
    """携带词簇主词、稳定键及其完整成员集合。"""

    id: str
    representative_name: str
    normalized_key: str
    linked_term_id: str | None
    members: tuple[TermClusterMemberUpsert, ...]


class WeeklyNormalizationBatch(DomainModel):
    """携带一次周批的确定性词簇及完整案例贡献命令。"""

    run_id: str
    clusters: tuple[TermClusterUpsert, ...]
    contribution_commands: tuple[AppendContributionSetCommand, ...]


class WeeklyLexiconResult(DomainModel):
    """返回卡09执行结果、候选ID及阈值报告。"""

    job_id: str
    run_id: str
    state: JobState
    input_manifest_hash: str | None
    input_count: int | None
    input_failed_count: int
    statistics_set_id: str | None
    pending_candidate_ids: tuple[str, ...]
    observing_candidate_ids: tuple[str, ...]
    threshold_report: dict[str, object]


class TermHeat(DomainModel):
    """表示仓储返回的四周词频聚合结果。"""

    term_id: str
    occurrence_count: int
    document_count: int


class ContributionItem(DomainModel):
    """表示完整贡献集合中的一个词簇计数成员。"""

    id: str
    cluster_id: str
    occurrence_count: int
    document_present: int


class AppendContributionSetCommand(DomainModel):
    """携带追加一版完整案例贡献所需的头和全部成员。"""

    id: str
    case_id: str
    week_start: datetime
    revision_no: int
    input_item_id: str
    source_analysis_id: str
    normalization_json: str
    supersedes_set_id: str | None
    contributions: tuple[ContributionItem, ...]


# WeeklyNormalizationBatch在周批DTO区先声明，以便读者按流水线顺序理解；
# 到贡献命令定义完成后重建模型，避免Pydantic把前向引用留到首次运行才报错。
WeeklyNormalizationBatch.model_rebuild()


class ContributionSet(DomainModel):
    """表示某案例在某周的完整贡献版本。"""

    id: str
    case_id: str
    week_start: datetime
    revision_no: int
    input_item_id: str
    source_analysis_id: str
    normalization_json: str
    supersedes_set_id: str | None
    status: ContributionSetStatus
    created_at: datetime
    contributions: tuple[ContributionItem, ...]


class StatisticsSetCaseInput(DomainModel):
    """表示统计集合锁定的一个案例贡献版本。"""

    case_id: str
    week_start: datetime
    contribution_set_id: str
    eligible: bool
    exclusion_reason: str | None


class StatisticsSnapshotInput(DomainModel):
    """表示发布统计集合时携带的一个周词簇快照。"""

    id: str
    cluster_id: str
    week_start: datetime
    occurrence_count: int
    document_count: int
    representative_name: str
    computed_at: datetime
    stats_revision: int
    eligibility_revision: int


class PublishStatisticsSetCommand(DomainModel):
    """携带原子发布统计集合所需的完整头和成员。"""

    id: str
    run_id: str
    window_start: datetime
    window_end: datetime
    stats_revision: int
    eligibility_revision: int
    rules_json: str
    manifest_hash: str
    cases: tuple[StatisticsSetCaseInput, ...]
    snapshots: tuple[StatisticsSnapshotInput, ...]


class StatisticsSet(DomainModel):
    """表示一次可复现的四周统计集合。"""

    id: str
    run_id: str
    window_start: datetime
    window_end: datetime
    stats_revision: int
    eligibility_revision: int
    rules_json: str
    manifest_hash: str | None
    status: StatisticsSetStatus
    created_at: datetime
    cases: tuple[StatisticsSetCaseInput, ...]
    snapshots: tuple[StatisticsSnapshotInput, ...]


class LexiconCandidateCreate(DomainModel):
    """携带创建词库候选所需的完整持久化字段。"""

    id: str
    run_id: str
    cluster_id: str
    proposed_name: str
    four_week_occurrences: int
    four_week_documents: int
    active_weeks: int
    stability_score: float
    statistics_set_id: str
    supersedes_candidate_id: str | None = None
    status: LexiconCandidateStatus

    def __init__(self, **data: object) -> None:
        """把候选写边界校验失败转换为稳定领域错误。"""
        try:
            super().__init__(**data)
        except ValidationError as error:
            raise DomainError("candidate_not_reviewable") from error

    @model_validator(mode="after")
    def require_weekly_candidate_status(self) -> LexiconCandidateCreate:
        """限制卡09只能创建待审核或观察中候选。"""
        if self.status not in {LexiconCandidateStatus.PENDING, LexiconCandidateStatus.OBSERVING}:
            raise DomainError("candidate_not_reviewable")
        return self


class ChatSession(DomainModel):
    """为会话仓储交换会话归属与修订号。"""

    id: str
    owner: SessionOwner
    title: str
    revision: int = 1


class UsagePrincipal(DomainModel):
    """表示经过可信上层认证的真实用量主体。"""

    principal_type: PrincipalType
    user_id: str | None = None
    guest_device_id: str | None = None

    @model_validator(mode="after")
    def require_matching_identity(self) -> UsagePrincipal:
        """确保主体类型与用户或游客标识严格匹配。

        Returns:
            已通过USER、GUEST或SYSTEM真值表校验的主体。

        Raises:
            DomainError: 主体类型与真实标识组合不匹配。
        """
        valid = {
            PrincipalType.USER: self.user_id is not None and self.guest_device_id is None,
            PrincipalType.GUEST: self.user_id is None and self.guest_device_id is not None,
            PrincipalType.SYSTEM: self.user_id is None and self.guest_device_id is None,
        }
        if not valid[self.principal_type]:
            raise DomainError("principal_mismatch")
        return self


class QuotaCheck(DomainModel):
    """承载纯读取配额预检所需的可信主体与请求信息。"""

    principal: UsagePrincipal
    request_id: str
    task_type: str
    estimated_tokens: int = 0


class QuotaDecision(DomainModel):
    """返回纯配额预检结果，不把预检冒充数据库预占授权。"""

    allowed: bool
    reason: QuotaRejectReason | None = None
    dimension: QuotaDimension | None = None
    reservation_id: str | None = None


class UsageReservation(DomainModel):
    """表示一次可信主体用量预占命令。"""

    principal: UsagePrincipal
    request_id: str
    policy_version: str
    reserved_tokens: int = 0
    session_id: str | None = None


class UsageSettlement(DomainModel):
    """表示一次已调用模型的用量结算命令。"""

    principal: UsagePrincipal
    request_id: str
    business_date: str
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost: float = 0


class JobRun(DomainModel):
    """表示带纯内存状态迁移的后台任务。"""

    id: str
    state: JobState
    lease_until: datetime | None = None
    attempt: int = 0

    def transition(self, target: JobState) -> JobRun:
        """按批准的任务状态关系返回新任务对象。

        Args:
            target: 要进入的任务状态。

        Returns:
            状态已改变的新任务，原对象保持不变。

        Raises:
            DomainError: 当前状态到目标状态的迁移未获允许。
        """
        allowed = {
            JobState.RUNNING: {JobState.SUCCESS, JobState.FAILED},
            JobState.FAILED: {JobState.RESUMED},
            JobState.RESUMED: {JobState.SUCCESS, JobState.FAILED},
        }
        if target not in allowed.get(self.state, set()):
            raise DomainError("invalid_job_state_transition")
        return self.model_copy(update={"state": target})


class JobStepResult(DomainModel):
    """表示仓储记录的单个任务步骤结果。"""

    job_id: str
    step: PipelineStep
    state: JobState
    checkpoint: Mapping[str, object] | None = None


class ApprovedAlias(DomainModel):
    """表示一次审核中被显式批准写入的同义词。"""

    alias: str
    normalized_alias: str


class CandidateApproval(DomainModel):
    """表示用户批准词库候选的命令。"""

    candidate_id: str
    reviewer_id: str
    canonical_name: str
    expected_statistics_set_id: str
    normalized_name: str
    definition: str
    reason: str
    aliases: tuple[ApprovedAlias, ...]


class CandidateRejection(DomainModel):
    """表示用户拒绝词库候选的命令。"""

    candidate_id: str
    reviewer_id: str
    reason: str
    expected_statistics_set_id: str


class Message(DomainModel):
    """表示传给 LLM 端口的单条消息。"""

    role: MessageRole
    content: str


class TranscriptSegment(DomainModel):
    """表示一段带时间范围和不可信来源标记的字幕。"""

    seq: int
    start_ms: int
    end_ms: int
    text: str
    source: Literal["OFFICIAL", "ASR"]
    content_origin: Literal["UNTRUSTED_EXTERNAL"] = "UNTRUSTED_EXTERNAL"
    sanitization_version: Literal["external-text-nfkc-v1"] = "external-text-nfkc-v1"

    @model_validator(mode="after")
    def validate_timing(self) -> TranscriptSegment:
        """确保序号和起点非负且终点严格晚于起点。"""
        if self.seq < 0 or self.start_ms < 0 or self.end_ms <= self.start_ms or not self.text:
            raise DomainError("invalid_subtitle_payload")
        return self


class TranscriptPayload(DomainModel):
    """表示官方字幕、ASR 字幕或明确缺失的统一结果。"""

    video_ref: str
    text: str | None
    source: Literal["OFFICIAL", "ASR", "NONE"]
    segments: tuple[TranscriptSegment, ...]
    is_complete: bool
    quality_code: Literal["NO_SUBTITLE"] | None
    content_origin: Literal["UNTRUSTED_EXTERNAL"] = "UNTRUSTED_EXTERNAL"
    sanitization_version: Literal["external-text-nfkc-v1"] = "external-text-nfkc-v1"

    @model_validator(mode="after")
    def validate_invariants(self) -> TranscriptPayload:
        """保持成功字幕与明确缺失两种状态互斥且自洽。"""
        if not self.video_ref:
            raise DomainError("invalid_subtitle_payload")
        if self.source == "NONE":
            if (
                self.text is not None
                or self.segments
                or self.is_complete
                or self.quality_code != "NO_SUBTITLE"
            ):
                raise DomainError("invalid_subtitle_payload")
            return self
        expected_text = "\n".join(segment.text for segment in self.segments)
        expected_seq = tuple(range(len(self.segments)))
        if (
            not self.text
            or not self.segments
            or not self.is_complete
            or self.quality_code is not None
            or tuple(segment.seq for segment in self.segments) != expected_seq
            or any(segment.source != self.source for segment in self.segments)
            or self.text != expected_text
        ):
            raise DomainError("invalid_subtitle_payload")
        return self


class RecordedVideo(DomainModel):
    """表示清洗后可交给业务层的 B站录制视频。"""

    platform: Literal["bilibili"]
    external_id: str
    canonical_url: str
    title: str
    author: str | None
    description: str | None
    tags: tuple[str, ...]
    transcript: TranscriptPayload
    published_at: datetime | None
    collected_at: datetime
    views: int | None
    likes: int | None
    content_hash: str
    raw_metadata_json: str
    retention: Literal["PERMANENT"] = "PERMANENT"
    content_origin: Literal["UNTRUSTED_EXTERNAL"] = "UNTRUSTED_EXTERNAL"
    sanitization_version: Literal["external-text-nfkc-v1"] = "external-text-nfkc-v1"

    @field_validator("views", "likes", mode="after")
    @classmethod
    def validate_optional_counts(cls, value: int | None) -> int | None:
        """拒绝视频统计中的负计数。"""
        if value is not None and value < 0:
            raise DomainError("invalid_external_content")
        return value

    @field_validator("content_hash", mode="after")
    @classmethod
    def validate_content_hash(cls, value: str) -> str:
        """确保重复候选摘要为小写 SHA-256。"""
        if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
            raise DomainError("invalid_external_content")
        return value


class RecordedComment(DomainModel):
    """表示去除作者身份后可持久化的录制评论。"""

    external_comment_id: str
    video_ref: str
    parent_external_comment_id: str | None
    author_hash: str
    content: str
    like_count: int
    published_at: datetime | None
    collected_at: datetime
    content_origin: Literal["UNTRUSTED_EXTERNAL"] = "UNTRUSTED_EXTERNAL"
    sanitization_version: Literal["external-text-nfkc-v1"] = "external-text-nfkc-v1"

    @field_validator("like_count", mode="after")
    @classmethod
    def validate_like_count(cls, value: int) -> int:
        """拒绝评论中的负点赞数。"""
        if value < 0:
            raise DomainError("invalid_external_content")
        return value


class AsrRequest(DomainModel):
    """携带已校验来源、大小和时长的内存音频。"""

    video_ref: str
    audio_bytes: bytes
    media_type: Literal["audio/mpeg", "audio/mp4", "audio/wav"]
    duration_ms: int
    language: Literal["zh"] = "zh"

    @model_validator(mode="after")
    def validate_payload(self) -> AsrRequest:
        """拒绝空音频、空引用或非正时长。"""
        if not self.video_ref or not self.audio_bytes or self.duration_ms <= 0:
            raise DomainError("invalid_asr_payload")
        return self


class ScoringRequest(DomainModel):
    """携带一次心理词评分所需的请求标识和原始正文。"""

    run_id: str
    session_id: str
    category_id: str
    content: str


class CategoryWeightEvidence(DomainModel):
    """表示案例分析下分类置信度与词置信度的联合证据。"""

    case_id: str
    analysis_id: str
    category_id: str
    category_confidence: float
    term_confidence: float


class SupportCaseInput(DomainModel):
    """保存相关性计算使用的案例原始拼接文本。"""

    case_id: str
    text: str


class ScoringTermInput(DomainModel):
    """汇总一个正式词在冻结统计集内的全部评分原料。"""

    term: PsychTerm
    aliases: tuple[str, ...]
    four_week_documents: int
    category_evidence: tuple[CategoryWeightEvidence, ...]
    support_cases: tuple[SupportCaseInput, ...]


class ScoringContext(DomainModel):
    """汇总冻结统计集及其全部正式词评分输入。"""

    statistics_set: StatisticsSet
    terms: tuple[ScoringTermInput, ...]


class ScoringRunCreate(DomainModel):
    """描述待原子写入的评分运行头。"""

    id: str
    session_id: str
    input_hash: str
    category_id: str
    config_version: str
    statistics_set_id: str
    created_at: datetime


class ScoringItemCreate(DomainModel):
    """描述待原子写入的一条评分明细。"""

    run_id: str
    term_id: str
    category_score: float
    heat_score: float
    relevance_score: float
    total_score: float
    rank: int
    explanation_json: str


class SupportCaseEvidence(DomainModel):
    """保存单个支持案例的字符相似度复算依据。"""

    case_id: str
    intersection_count: int
    union_count: int
    similarity: float
    case_text_hash: str


class ScoringEvidence(DomainModel):
    """保存一条评分的分子、计数和相关性复算依据。"""

    schema_version: str
    config_version: str
    statistics_set_id: str
    statistics_manifest_hash: str
    category_numerator: float
    category_denominator: float
    term_four_week_documents: int
    category_max_four_week_documents: int
    keyword_count: int
    matched_keywords: tuple[str, ...]
    keyword_hit_rate: float
    character_ngram_n: int
    character_ngram_similarity: float
    support_cases: tuple[SupportCaseEvidence, ...]
    rounding_decimal_places: int


class ScoredTerm(DomainModel):
    """表示完成量化、排序和排名的一条正式词评分。"""

    term_id: str
    canonical_name: str
    category_score: float
    heat_score: float
    relevance_score: float
    total_score: float
    rank: int
    evidence: ScoringEvidence


class ScoringResult(DomainModel):
    """返回完整主词排名、Top-3 展示和不足标记。"""

    run_id: str
    session_id: str
    input_hash: str
    category_id: str
    config_version: str
    statistics_set_id: str
    requested_count: int
    returned_count: int
    is_shortage: bool
    all_items: tuple[ScoredTerm, ...]
    top_items: tuple[ScoredTerm, ...]
    created_at: datetime


TModel = TypeVar("TModel", bound=BaseModel)


class LLMAttempt(DomainModel):
    """保存一次Provider尝试的脱敏计量回执。"""

    model_call_id: str
    input_tokens: int
    output_tokens: int
    estimated_cost: float
    provider_called: bool
    zero_consumption_proven: bool
    retryable: bool
    retry_after_seconds: float | None


class LLMGeneration(DomainModel, Generic[TModel]):
    """返回结构化模型结果及本次请求的全部真实尝试。"""

    output: TModel
    attempts: tuple[LLMAttempt, ...]


class TrendEvidenceCase(DomainModel):
    """表示热点候选中可回指当前成功分析的真实案例证据。"""

    case_id: str
    analysis_id: str
    case_revision: int
    category_id: str
    category_confidence: float
    platform: str
    title: str
    collected_at: datetime
    views: int
    likes: int


class TrendCandidate(DomainModel):
    """表示确定性聚合后的一个热点分类候选。"""

    category_id: str
    category_name: str
    case_count: int
    views_sum: int
    likes_sum: int
    latest_collected_at: datetime
    evidence_cases: tuple[TrendEvidenceCase, ...]
    fit_reason: str


class TrendRecommendation(DomainModel):
    """返回热点候选、完整方向稿及其PENDING提案。"""

    session_id: str
    window_start: datetime
    window_end: datetime
    input_hash: str
    candidates: tuple[TrendCandidate, ...]
    assistant_text: str
    proposal: AIProposal
    replayed: bool


class TrendContextQuery(DomainModel):
    """携带热点窗口、所有权和服务端当前版本查询条件。"""

    session_id: str
    script_id: str
    owner: SessionOwner
    user_direction: str
    editor_version_id: str
    category_ids: tuple[str, ...] = ()
    window_start: datetime
    window_end: datetime


class TrendContext(DomainModel):
    """返回热点Agent可消费的确定性聚合上下文。"""

    session_id: str
    script_id: str
    current_version_id: str
    window_start: datetime
    window_end: datetime
    categories: tuple[TrendCandidate, ...]


class TrendRecommendationCommand(DomainModel):
    """携带一次热点推荐所需的可信主体、方向和窗口时钟。"""

    session_id: str
    script_id: str | None = None
    owner: SessionOwner
    principal: UsagePrincipal
    user_direction: str
    editor_version_id: str | None = None
    category_ids: tuple[str, ...] = ()
    now: datetime


class StructuredTrendCandidate(DomainModel):
    """约束模型只能在输入热点分类和案例ID内给出理由。"""

    category_id: str
    category_name: str
    evidence_case_ids: tuple[str, ...]
    fit_reason: str


class StructuredTrendRecommendation(DomainModel):
    """约束热点模型返回自然语言回复、完整方向稿和候选选择。"""

    assistant_text: str
    direction_draft: str
    candidates: tuple[StructuredTrendCandidate, ...]


class ConfirmedDirection(DomainModel):
    """表示会话中已确认方向及可选绑定评分运行。"""

    schema_version: Literal["confirmed-direction-v1"] = "confirmed-direction-v1"
    category_id: str
    category_name: str
    user_direction: str
    evidence_case_ids: tuple[str, ...]
    trend_input_hash: str
    confirmed_at: datetime
    selected_scoring_run_id: str | None = None


class ConfirmDirectionCommand(DomainModel):
    """携带采纳方向稿并写入会话确认状态所需材料。"""

    session_id: str
    script_id: str
    owner: SessionOwner
    proposal_id: str
    expected_version_id: str
    category_id: str
    category_name: str
    user_direction: str
    evidence_case_ids: tuple[str, ...]
    trend_input_hash: str
    confirmed_at: datetime
    expected_revision: int


class ConfirmedDirectionResult(DomainModel):
    """返回方向确认事务产生的状态、审计、文档和版本。"""

    direction: ConfirmedDirection
    proposal_decision: ProposalDecisionRecord
    document: ScriptDocument
    resulting_version: ScriptVersion


class BindScoringRunCommand(DomainModel):
    """携带同会话评分运行绑定的乐观锁材料。"""

    session_id: str
    owner: SessionOwner
    scoring_run_id: str
    expected_revision: int


class CreativeTurnCommand(DomainModel):
    """携带一次共创请求的主体、编辑基线和评分运行。"""

    session_id: str
    script_id: str
    owner: SessionOwner
    principal: UsagePrincipal
    message: str
    editor_version_id: str
    scoring_run_id: str


class CoauthorContextQuery(DomainModel):
    """携带读取共创完整上下文所需的所有权与版本条件。"""

    session_id: str
    script_id: str
    owner: SessionOwner
    editor_version_id: str
    scoring_run_id: str


class CoauthorContext(DomainModel):
    """汇总当前剧本、即时diff、确认方向、评分与最近消息。"""

    session_id: str
    script_id: str
    current_version: ScriptVersion
    last_ai_version: ScriptVersion | None
    detected_user_edits: DiffResult
    confirmed_direction: ConfirmedDirection
    scoring_result: ScoringResult
    recent_messages: tuple[Message, ...]


class StructuredCreativeTurn(DomainModel):
    """约束共创模型返回回复、完整剧本、固定词序和真实证据。"""

    assistant_text: str
    complete_script: str
    used_term_ids: tuple[str, ...]
    evidence_case_ids: tuple[str, ...]


class AppendCreativeTurnCommand(DomainModel):
    """携带原子写入两消息与一个PENDING提案的全部字段。"""

    task_type: Literal["TREND_ADVISOR", "SCRIPT_COAUTHOR"]
    input_hash: str
    user_message_id: str
    assistant_message_id: str
    proposal_id: str
    model_call_id: str
    session_id: str
    script_id: str
    owner: SessionOwner
    expected_current_version_id: str
    user_message: str
    assistant_text: str
    proposal_content: str
    unified_diff: str
    created_at: datetime


class CreativeReplayQuery(DomainModel):
    """携带按派生ID回放成功创作轮次所需字段。"""

    task_type: Literal["TREND_ADVISOR", "SCRIPT_COAUTHOR"]
    input_hash: str
    session_id: str
    script_id: str
    owner: SessionOwner
    expected_current_version_id: str
    user_message_id: str
    assistant_message_id: str
    proposal_id: str


class CreativeTurnResult(DomainModel):
    """返回已持久化创作轮次、即时diff、固定Top-3和证据。"""

    input_hash: str
    user_message_id: str
    assistant_message_id: str
    assistant_text: str
    proposal: AIProposal
    detected_user_edits: DiffResult
    selected_psychology: tuple[ScoredTerm, ...]
    evidence_case_ids: tuple[str, ...]
    replayed: bool
