"""卡01基础设施与仓储能力的结构化端口。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol, TypeVar, runtime_checkable

from pydantic import BaseModel

from app.domain.entities import (
    AccessTokenClaims,
    AdminBootstrapResult,
    AIProposal,
    AnalyzeCaseCommand,
    AppendContributionSetCommand,
    AppendCreativeTurnCommand,
    AppendUserEditCommand,
    AsrRequest,
    BindScoringRunCommand,
    CandidateApproval,
    CandidateRejection,
    CaseAnalysisInput,
    CaseAnalysisResult,
    CaseCreateCommand,
    CaseDuplicateQuery,
    CaseListQuery,
    CaseRevisionPatch,
    ChatSession,
    CoauthorContext,
    CoauthorContextQuery,
    CollectionPersistResult,
    ConfirmDirectionCommand,
    ConfirmedDirection,
    ConfirmedDirectionResult,
    ContributionSet,
    CreateInitialScriptCommand,
    CreativeReplayQuery,
    CreativeTurnResult,
    DecideProposalCommand,
    GuestCredentialClaims,
    GuestDeviceCreate,
    GuestDeviceRecord,
    JobRun,
    JobState,
    JobStepResult,
    LexiconCandidate,
    LexiconCandidateCreate,
    LLMGeneration,
    ManagedUser,
    ManagedUserPage,
    Message,
    PipelineStep,
    ProposalDecisionRecord,
    ProposalDecisionResult,
    PsychTerm,
    PublishStatisticsSetCommand,
    QuotaCheck,
    QuotaDecision,
    RecordedComment,
    RecordedVideo,
    Role,
    ScoringContext,
    ScoringItemCreate,
    ScoringResult,
    ScoringRunCreate,
    ScriptDocument,
    ScriptMutationResult,
    ScriptVersion,
    SessionOwner,
    StatisticsSet,
    StructuredCaseAnalysis,
    TermHeat,
    TranscriptPayload,
    TranscriptSegment,
    TrendContext,
    TrendContextQuery,
    UsageEvent,
    UsagePrincipal,
    UsageReservation,
    UsageSettlement,
    UserAuthRecord,
    UserCreate,
    UserListQuery,
    UserStatus,
    VideoCase,
    WeeklyExtractionBatch,
    WeeklyInputManifest,
    WeeklyLexiconCommand,
    WeeklyLexiconRunRecord,
    WeeklyNormalizationBatch,
)

# 创建一个名为T的类型变量，该变量必须继承自BaseModel
# 这意味着T可以是任何BaseModel的子类
# 这种类型变量常用于泛型类型提示，表示可以是任何BaseModel的子类
T = TypeVar("T", bound=BaseModel)


@runtime_checkable
class LLMPort(Protocol):
    """约束结构化 LLM 生成器的最小能力。"""

    def generate(self, messages: Sequence[Message], schema: type[T], task_type: str) -> T:
        """按指定 Pydantic schema 返回结构化结果。

        Args:
            messages: 已整理的上下文消息序列。
            schema: 期望模型返回的数据结构类型。
            task_type: 用于模型路由与审计的任务类型。

        Returns:
            通过传入 schema 校验的结果。
        """
        ...

    def generate_metered(
        self,
        messages: Sequence[Message],
        schema: type[T],
        task_type: str,
        request_id: str,
    ) -> LLMGeneration[T]:
        """按指定schema返回结构化结果和全部脱敏attempt回执。"""
        ...


@runtime_checkable
class CrawlerPort(Protocol):
    """约束平台爬虫适配器的录制型读取能力。"""

    def fetch_video(self, video_ref: str) -> RecordedVideo:
        """读取单个视频的录制型元数据。"""
        ...

    def fetch_comments(self, video_ref: str) -> Sequence[RecordedComment]:
        """读取单个视频的录制型评论序列。"""
        ...

    def search_by_keyword(self, keyword: str, limit: int, order: str = "pubdate") -> Sequence[str]:
        """按关键词、上限和排序读取已验证的平台 ID 候选。"""
        ...

    def fetch_popular_bvids(
        self, page: int = 1, page_size: int = 20
    ) -> tuple[tuple[str, ...], bool]:
        """按页读取热门 BVID 与是否已无后续页。"""
        ...

    def list_weekly_issues(self) -> tuple[tuple[int, int], ...]:
        """读取周榜期号及各期状态。"""
        ...

    def fetch_weekly_issue_bvids(self, number: int) -> tuple[str, ...]:
        """按期号读取该期周榜的 BVID。"""
        ...


@runtime_checkable
class AsrPort(Protocol):
    """约束只接收已校验内存音频的语音转写能力。"""

    def transcribe(self, request: AsrRequest) -> TranscriptPayload:
        """把已完成来源校验和限额检查的音频转成标准字幕。"""
        ...


@runtime_checkable
class ClockPort(Protocol):
    """为时间敏感逻辑提供可替换的 UTC 时钟。"""

    def now(self) -> datetime:
        """返回当前带时区 UTC 时间。"""
        ...


@runtime_checkable
class IdentityRepositoryPort(Protocol):
    """约束注册用户、撤销版本与游客设备的身份持久化能力。"""

    def create_user(self, command: UserCreate) -> UserAuthRecord:
        """创建注册用户并返回身份服务内部投影。"""
        ...

    def get_user_by_normalized_email(self, normalized_email: str) -> UserAuthRecord | None:
        """按规范邮箱读取用户，未命中返回None。"""
        ...

    def get_user_by_id(self, user_id: str) -> UserAuthRecord | None:
        """按用户ID读取用户，未命中返回None。"""
        ...

    def increment_token_version(self, user_id: str) -> UserAuthRecord:
        """原子递增撤销版本并返回提交后的用户投影。"""
        ...

    def change_password(
        self, user_id: str, expected_token_version: int, password_hash: str
    ) -> UserAuthRecord:
        """以单条条件UPDATE替换密码哈希并递增撤销版本，失配返回invalid_token。"""
        ...

    def get_or_create_guest_device(self, command: GuestDeviceCreate) -> GuestDeviceRecord:
        """按服务端设备标识取得或创建游客设备。"""
        ...

    def get_guest_device(self, device_id: str) -> GuestDeviceRecord | None:
        """按设备ID读取游客设备，未命中返回None。"""
        ...

    def create_or_promote_admin(
        self, command: UserCreate, *, reset_password: bool = False
    ) -> AdminBootstrapResult:
        """幂等创建、提升或重新启用管理员，按需重置密码。"""
        ...

    def list_users(self, query: UserListQuery) -> ManagedUserPage:
        """按稳定游标和可选过滤条件返回脱敏用户页。"""
        ...

    def set_role(
        self,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        role: Role,
    ) -> ManagedUser:
        """以角色和状态CAS原子修改目标角色。"""
        ...

    def set_status(
        self,
        user_id: str,
        expected_role: Role,
        expected_status: UserStatus,
        status: UserStatus,
    ) -> ManagedUser:
        """以角色和状态CAS原子修改目标状态。"""
        ...


@runtime_checkable
class PasswordHasherPort(Protocol):
    """约束不可逆密码哈希与验证的最小能力。"""

    def hash(self, password: str) -> str:
        """为明文密码生成带随机盐的不可逆哈希。"""
        ...

    def verify(self, password: str, password_hash: str) -> bool:
        """验证密码是否匹配给定哈希。"""
        ...


@runtime_checkable
class JwtPort(Protocol):
    """约束固定声明访问令牌的签发与显式时间验证。"""

    def encode(self, claims: AccessTokenClaims) -> str:
        """把六项访问声明签发为令牌。"""
        ...

    def decode(self, token: str, now: datetime) -> AccessTokenClaims:
        """按调用方传入时间验证并返回六项访问声明。"""
        ...


@runtime_checkable
class GuestCredentialPort(Protocol):
    """约束游客设备指纹与无自动过期匿名凭证。"""

    def fingerprint(self, raw_device_id: str) -> str:
        """计算不保存原始设备秘密的HMAC摘要。"""
        ...

    def encode(self, claims: GuestCredentialClaims) -> str:
        """签发绑定设备摘要的游客凭证。"""
        ...

    def decode(self, token: str, now: datetime) -> GuestCredentialClaims:
        """按显式时间验证并返回游客声明。"""
        ...


@runtime_checkable
class QuotaPolicyPort(Protocol):
    """约束服务端配额预检、原子预占与终决编排能力。"""

    def check(self, request: QuotaCheck) -> QuotaDecision:
        """无副作用地预检当前服务端策略。"""
        ...

    def reserve(self, request: UsageReservation) -> UsageEvent:
        """以数据库原子操作取得真正的生成授权。"""
        ...

    def settle(self, request: UsageSettlement) -> UsageEvent:
        """结算已调用Provider的预占事件。"""
        ...

    def release(self, principal: UsagePrincipal, request_id: str) -> UsageEvent:
        """释放确定未调用Provider的预占事件。"""
        ...


@runtime_checkable
class CaseRepositoryPort(Protocol):
    """约束案例仓储的卡03能力白名单。"""

    def add(self, command: CaseCreateCommand) -> VideoCase:
        """新增并返回案例。"""
        ...

    def store_collection(
        self,
        command: CaseCreateCommand,
        tags: Sequence[str],
        comments: Sequence[RecordedComment],
        transcript_segments: Sequence[TranscriptSegment],
        daily_window_start: datetime | None = None,
        daily_window_end: datetime | None = None,
        daily_limit: int | None = None,
    ) -> CollectionPersistResult:
        """在单事务中保存案例和采集证据，可原子重验每日新增配额。"""
        ...

    def count_daily_collections(self, platform: str, start: datetime, end: datetime) -> int:
        """统计平台在 UTC 半开时间窗内新增入库的案例数。"""
        ...

    def list_visible(self, query: CaseListQuery) -> Sequence[VideoCase]:
        """按查询条件返回有效可见案例。"""
        ...

    def revise(self, case_id: str, expected_revision: int, patch: CaseRevisionPatch) -> VideoCase:
        """按预期修订号更新允许修改的案例字段。"""
        ...

    def soft_delete(
        self,
        case_id: str,
        expected_revision: int,
        reason: str,
        actor_user_id: str,
    ) -> VideoCase:
        """隐藏并软删除指定案例。"""
        ...

    def restore(
        self,
        case_id: str,
        expected_revision: int,
        reason: str,
        actor_user_id: str,
    ) -> VideoCase:
        """按预期修订号恢复案例。"""
        ...

    def find_duplicate_candidates(self, query: CaseDuplicateQuery) -> Sequence[VideoCase]:
        """返回可能与输入案例重复的候选。"""
        ...

    def load_trend_context(self, query: TrendContextQuery) -> TrendContext:
        """按28天窗口返回可见current成功分析的稳定热点聚合。"""
        ...


@runtime_checkable
class CaseAnalysisRepositoryPort(Protocol):
    """约束分析Agent读取输入、幂等回放与原子保存。"""

    def load_analysis_input(self, case_id: str, expected_revision: int) -> CaseAnalysisInput:
        """读取指定当前修订的可回指证据和已批准候选。"""
        ...

    def get_analysis_replay(self, scope_key: str) -> CaseAnalysisResult | None:
        """按内部幂等作用域读取既有成功分析。"""
        ...

    def save_case_analysis(
        self,
        command: AnalyzeCaseCommand,
        analysis_input: CaseAnalysisInput,
        analysis: StructuredCaseAnalysis,
        input_hash: str,
        scope_key: str,
        created_at: datetime,
    ) -> CaseAnalysisResult:
        """在单事务中追加分析、标签并按修订条件切换指针。"""
        ...


@runtime_checkable
class CaseManagementRepositoryPort(Protocol):
    """约束案例管理服务可执行的修订与三态操作。"""

    def revise(self, case_id: str, expected_revision: int, patch: CaseRevisionPatch) -> VideoCase:
        """按乐观锁修订允许的业务字段。"""
        ...

    def hide(
        self, case_id: str, expected_revision: int, reason: str, actor_user_id: str
    ) -> VideoCase:
        """隐藏案例但保留全部历史。"""
        ...

    def soft_delete(
        self, case_id: str, expected_revision: int, reason: str, actor_user_id: str
    ) -> VideoCase:
        """软删除案例并保留全部历史。"""
        ...

    def restore(
        self, case_id: str, expected_revision: int, reason: str, actor_user_id: str
    ) -> VideoCase:
        """恢复软删案例并保持分析过期。"""
        ...


@runtime_checkable
class LexiconRepositoryPort(Protocol):
    """约束正式词检索与四周热度取数能力。"""

    def list_active_terms(self) -> Sequence[PsychTerm]:
        """只返回已批准的 ACTIVE 正式词。"""
        ...

    def resolve_alias(self, normalized_alias: str) -> str | None:
        """返回规范同义词唯一指向的正式词 ID，未命中返回 None。"""
        ...

    def aggregate_four_week_heat(self, now: datetime) -> Sequence[TermHeat]:
        """以注入时间为边界返回四周热度，计算由卡03实现。"""
        ...


@runtime_checkable
class WeeklyLexiconRepositoryPort(Protocol):
    """约束周批不可变贡献、统计发布与候选写入能力。"""

    def append_contribution_set(self, command: AppendContributionSetCommand) -> ContributionSet:
        """追加并返回完整案例贡献版本。"""
        ...

    def publish_statistics_set(self, command: PublishStatisticsSetCommand) -> StatisticsSet:
        """原子发布并返回统计集合。"""
        ...

    def create_candidates(
        self, commands: Sequence[LexiconCandidateCreate]
    ) -> Sequence[LexiconCandidate]:
        """批量创建并返回词库审核候选。"""
        ...

    def start_or_get_run(
        self, command: WeeklyLexiconCommand, idempotency_key: str, rules_hash: str
    ) -> WeeklyLexiconRunRecord:
        """创建或按幂等键读取周任务头，必要时原ID续跑。"""
        ...

    def lock_or_load_inputs(
        self,
        run_id: str,
        week_start: datetime,
        week_end: datetime,
        locked_at: datetime,
    ) -> WeeklyInputManifest:
        """冻结或读取稳定排序的有效案例输入manifest。"""
        ...

    def save_extraction_batch(self, command: WeeklyExtractionBatch) -> None:
        """以短事务保存一个输入的完整原始提取批次。"""
        ...

    def save_normalization_batch(self, command: WeeklyNormalizationBatch) -> None:
        """以短事务保存词簇、成员及完整贡献集合。"""
        ...

    def record_weekly_step(self, result: JobStepResult) -> JobStepResult:
        """记录卡09允许的单个步骤终态。"""
        ...

    def finish_run(
        self,
        run_id: str,
        state: JobState,
        error_code: str | None,
        statistics_set_id: str | None = None,
    ) -> WeeklyLexiconRunRecord:
        """终结原周任务并返回最新运行记录。"""
        ...


@runtime_checkable
class SessionRepositoryPort(Protocol):
    """约束会话所有权、软删除和乐观锁能力。"""

    def create(self, session: ChatSession) -> ChatSession:
        """创建并返回会话。"""
        ...

    def get_owned(self, session_id: str, owner: SessionOwner) -> ChatSession | None:
        """按所有者返回会话，不存在或不属于该主体时返回 None。"""
        ...

    def list_owned(self, owner: SessionOwner) -> Sequence[ChatSession]:
        """返回指定所有者的有效会话。"""
        ...

    def rename(
        self,
        session_id: str,
        owner: SessionOwner,
        title: str,
        expected_revision: int,
    ) -> ChatSession:
        """校验所有权和修订号后重命名会话。"""
        ...

    def soft_delete(
        self, session_id: str, owner: SessionOwner, expected_revision: int
    ) -> ChatSession:
        """校验所有权和修订号后软删除会话。"""
        ...

    def save_with_revision(self, session: ChatSession, expected_revision: int) -> ChatSession:
        """以乐观锁保存并返回新修订会话。"""
        ...

    def bind_scoring_run(self, command: BindScoringRunCommand) -> ConfirmedDirection:
        """把同会话评分运行原子绑定到已确认方向。"""
        ...


@runtime_checkable
class ScriptRepositoryPort(Protocol):
    """约束剧本文档、版本与提案终决的单事务聚合能力。"""

    def create_initial(self, command: CreateInitialScriptCommand) -> ScriptMutationResult:
        """原子创建文档与INITIAL版本。"""
        ...

    def get_document_owned(self, script_id: str, owner: SessionOwner) -> ScriptDocument | None:
        """按根会话所有权读取未删剧本文档。"""
        ...

    def get_version_owned(self, version_id: str, owner: SessionOwner) -> ScriptVersion | None:
        """按根会话所有权读取单个版本。"""
        ...

    def list_versions_owned(self, script_id: str, owner: SessionOwner) -> Sequence[ScriptVersion]:
        """按版本号稳定返回自有文档的只读历史。"""
        ...

    def get_proposal_owned(self, proposal_id: str, owner: SessionOwner) -> AIProposal | None:
        """按根会话所有权读取单个提案。"""
        ...

    def list_proposals_owned(self, script_id: str, owner: SessionOwner) -> Sequence[AIProposal]:
        """按创建时间稳定返回自有文档提案。"""
        ...

    def get_decision_owned(
        self, proposal_id: str, owner: SessionOwner
    ) -> ProposalDecisionRecord | None:
        """按根会话所有权读取唯一决策审计。"""
        ...

    def append_user_edit(self, command: AppendUserEditCommand) -> ScriptMutationResult:
        """按current指针CAS追加USER_EDIT并淘汰过期提案。"""
        ...

    def decide_proposal(self, command: DecideProposalCommand) -> ProposalDecisionResult:
        """原子终决提案并在采纳时追加AI_ACCEPT版本。"""
        ...

    def load_coauthor_context(self, query: CoauthorContextQuery) -> CoauthorContext:
        """读取当前剧本、即时diff、确认方向、评分与最近消息。"""
        ...

    def get_creative_turn_replay(self, query: CreativeReplayQuery) -> CreativeTurnResult | None:
        """按派生ID回读已成功原子落库的创作轮次。"""
        ...

    def append_creative_turn(self, command: AppendCreativeTurnCommand) -> CreativeTurnResult:
        """按current CAS原子写两消息与一个PENDING提案。"""
        ...

    def confirm_direction(self, command: ConfirmDirectionCommand) -> ConfirmedDirectionResult:
        """原子采纳方向稿并写入会话确认方向JSON。"""
        ...


@runtime_checkable
class UsageRepositoryPort(Protocol):
    """约束用量事件幂等预占、结算与释放能力。"""

    def get_by_request_id(self, principal: UsagePrincipal, request_id: str) -> UsageEvent | None:
        """按主体类型与请求号返回原事件，未命中返回 None。"""
        ...

    def reserve(self, request: UsageReservation) -> UsageEvent:
        """原子预占一次用量并返回事件。"""
        ...

    def settle(self, request: UsageSettlement) -> UsageEvent:
        """结算已调用模型的用量事件。"""
        ...

    def release(self, principal: UsagePrincipal, request_id: str) -> UsageEvent:
        """释放未调用模型的预占事件。"""
        ...


@runtime_checkable
class JobRepositoryPort(Protocol):
    """约束后台任务租约、步骤结果与续跑游标能力。"""

    def acquire_lease(self, job_id: str, lease_until: datetime) -> JobRun:
        """取得任务执行租约并返回任务。"""
        ...

    def finish(
        self,
        job_id: str,
        state: JobState,
        error_code: str | None,
        error_detail: str | None,
    ) -> JobRun:
        """以固定语义收口任务并返回最终状态。"""
        ...

    def record_step_result(self, result: JobStepResult) -> JobStepResult:
        """记录并返回单个任务步骤结果。"""
        ...

    def next_step_after_last_success(self, job_id: str) -> PipelineStep | None:
        """返回最后成功步骤之后的游标，全部完成时返回 None。"""
        ...

    def scan_due_job_ids(self, now: datetime, limit: int) -> tuple[str, ...]:
        """按当前 UTC 时间与上限，依到期时间和 ID 顺序返回可领任务 ID。"""
        ...

    def acquire_due_lease(
        self, job_id: str, now: datetime, lease_until: datetime, max_attempts: int
    ) -> JobRun | None:
        """原子领取首次或过期任务；成功返回新租约，条件不符不写库并返回 None。"""
        ...

    def resume_due_retry(
        self, job_id: str, now: datetime, lease_until: datetime, max_attempts: int
    ) -> JobRun | None:
        """原子重领到期的失败任务并增加尝试次数；条件不符返回 None。"""
        ...

    def renew_lease(
        self, job_id: str, lease_token: datetime, now: datetime, new_lease_until: datetime
    ) -> datetime | None:
        """核对执行态、精确租约令牌与时效后续租；成功返回新截止时间。"""
        ...

    def record_step_result_if_leased(
        self, result: JobStepResult, lease_token: datetime, now: datetime
    ) -> JobStepResult | None:
        """租约有效时同事务写步骤与断点；失租不写库并返回 None。"""
        ...

    def read_step_checkpoint(self, job_id: str, step_name: str) -> Mapping[str, object] | None:
        """只读返回指定步骤的内部断点载荷；无记录时返回None。"""
        ...

    def finish_if_leased(
        self,
        job_id: str,
        lease_token: datetime,
        now: datetime,
        state: JobState,
        error_code: str | None,
        error_detail: str | None,
        retry_at: datetime | None,
    ) -> JobRun | None:
        """租约有效时写终态或失败重试时间；失租不写库并返回 None。"""
        ...

    def max_ingested_weekly_issue_number(self) -> int | None:
        """返回已完整入库的最大周榜期号，无记录时返回 None。"""
        ...


@runtime_checkable
class LexiconReviewRepositoryPort(Protocol):
    """约束候选批准与拒绝的单事务审核能力。"""

    def approve_candidate(self, command: CandidateApproval) -> PsychTerm:
        """批准候选并返回正式心理词。"""
        ...

    def reject_candidate(self, command: CandidateRejection) -> LexiconCandidate:
        """拒绝并返回保留审计状态的候选。"""
        ...


@runtime_checkable
class ScoringRepositoryPort(Protocol):
    """约束评分上下文读取、幂等回放和原子持久化能力。"""

    def session_is_usable(self, session_id: str) -> bool:
        """判断会话是否存在且未软删除。"""
        ...

    def category_is_active(self, category_id: str) -> bool:
        """判断内容分类是否存在且启用。"""
        ...

    def get_published_statistics_set(
        self, window_start: datetime, window_end: datetime
    ) -> StatisticsSet | None:
        """返回精确窗口内最大修订的已发布统计集。"""
        ...

    def load_scoring_context(self, statistics_set_id: str, category_id: str) -> ScoringContext:
        """读取冻结统计集内全部正式词及其评分原料。"""
        ...

    def get_scoring_result(self, run_id: str) -> ScoringResult | None:
        """按运行 ID 回读完整评分结果，未命中返回None。"""
        ...

    def save_scoring_run(self, run: ScoringRunCreate, items: tuple[ScoringItemCreate, ...]) -> None:
        """以单事务写入评分头及全部明细。"""
        ...


@runtime_checkable
class ApiReadRepositoryPort(Protocol):
    """为卡12提供不暴露ORM与敏感列的窄读写投影。"""

    def accept_job(
        self,
        *,
        job_type: str,
        idempotency_key: str,
        payload_hash: str,
        scheduled_for: datetime,
        step_name: str,
        conflict_code: str = "immutable_history",
        payload: Mapping[str, object] | None = None,
    ) -> tuple[Mapping[str, object], bool]:
        """原子受理任务或回放同载荷任务，异载荷抛稳定冲突码。"""
        ...

    def get_job(self, job_id: str) -> Mapping[str, object] | None:
        """读取任务头和脱敏步骤，不返回内部错误或checkpoint。"""
        ...

    def list_job_inputs(
        self, job_id: str, cursor: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """分页读取周任务输入的安全字段。"""
        ...

    def list_candidates(
        self, status: str, cursor: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """分页读取候选及不含证据原文的审核投影。"""
        ...

    def get_candidate(self, candidate_id: str) -> Mapping[str, object] | None:
        """读取单个候选的安全审核材料。"""
        ...

    def list_cases(
        self,
        *,
        search_text: str | None,
        platform: str | None,
        visible: bool | None,
        cursor: str | None,
        limit: int,
        include_hidden: bool,
    ) -> tuple[Sequence[Mapping[str, object]], str | None, int]:
        """分页读取案例列表，非管理员永远排除隐藏和软删记录。"""
        ...

    def get_case(self, case_id: str, *, include_hidden: bool) -> Mapping[str, object] | None:
        """读取不含字幕、评论和原始元数据的案例详情。"""
        ...

    def list_case_duplicates(self, case_id: str) -> Sequence[Mapping[str, object]]:
        """返回显式重复关系，不执行未批准的相似度算法。"""
        ...

    def get_guest_quota(self, guest_device_id: str) -> Mapping[str, object] | None:
        """读取游客服务端次数计数投影。"""
        ...

    def get_usage(self, principal: UsagePrincipal) -> Mapping[str, object]:
        """聚合可信主体已结算用量，不返回请求键或内部策略。"""
        ...

    def list_sessions(
        self, owner: SessionOwner, cursor: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """分页读取注册用户未删除会话。"""
        ...

    def get_session_detail(
        self, session_id: str, owner: SessionOwner
    ) -> Mapping[str, object] | None:
        """读取自有会话、当前剧本和待处理提案。"""
        ...

    def list_messages(
        self, session_id: str, owner: SessionOwner, before: str | None, limit: int
    ) -> tuple[Sequence[Mapping[str, object]], str | None]:
        """分页读取自有会话消息。"""
        ...
