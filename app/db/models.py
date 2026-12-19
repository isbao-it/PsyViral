"""最终40张持久化表；02a/02b对象分别引用架构§9.8.2/§9.8.6。"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    REAL,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.domain.entities import (
    JobState,
    MessageRole,
    PipelineStep,
    PrincipalType,
    Role,
    ScriptOrigin,
    UsageStatus,
)
from app.domain.entities import ProposalDecision as ProposalStatus

# 架构§9.1：服务器生成的时间统一为UTC ISO-8601；不使用SQLite默认的空格分隔时间。
_UTC_NOW = text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))")


def _enum_values(column: str, enum: type[StrEnum]) -> str:
    """把卡01枚举转为CHECK值列表，迁移则独立冻结当时字面值。"""
    return column + " IN (" + ",".join("'" + item.value + "'" for item in enum) + ")"


class VideoCase(Base):
    """永久视频案例；revision用于乐观锁，current_analysis_id只作存在性引用，同属校验归卡03。"""

    __tablename__ = "video_cases"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_video_cases"),
        UniqueConstraint("platform", "external_id", name="uq_video_cases_platform_external_id"),
        UniqueConstraint("canonical_url", name="uq_video_cases_canonical_url"),
        Index("ix_video_cases_collected_at", "collected_at"),
        Index("ix_video_cases_published_at", "published_at"),
        Index("ix_video_cases_content_hash", "content_hash"),
        Index(
            "ix_video_cases_visible_deleted_at_collected_at",
            "visible",
            "deleted_at",
            "collected_at",
        ),
        Index("ix_video_cases_platform_views_id", "platform", "views", "id"),
        CheckConstraint("deleted_at IS NULL OR visible = 0", name="ck_video_cases_deleted_hidden"),
        ForeignKeyConstraint(
            ["current_analysis_id"],
            ["case_analyses.id"],
            name="fk_video_cases_current_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["duplicate_of_id"],
            ["video_cases.id"],
            name="fk_video_cases_duplicate_of_id_video_cases",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    platform: Mapped[str] = mapped_column(nullable=False)
    external_id: Mapped[str] = mapped_column(nullable=False)
    canonical_url: Mapped[str] = mapped_column(nullable=False)
    title: Mapped[str] = mapped_column(nullable=False)
    author: Mapped[str | None] = mapped_column(nullable=True)
    description: Mapped[str | None] = mapped_column(nullable=True)
    transcript: Mapped[str | None] = mapped_column(nullable=True)
    transcript_source: Mapped[str | None] = mapped_column(nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(nullable=True)
    collected_at: Mapped[datetime] = mapped_column(nullable=False)
    views: Mapped[int | None] = mapped_column(nullable=True)
    likes: Mapped[int | None] = mapped_column(nullable=True)
    content_hash: Mapped[str | None] = mapped_column(nullable=True)
    raw_metadata_json: Mapped[str | None] = mapped_column(nullable=True)
    retention: Mapped[str] = mapped_column(nullable=False, server_default="PERMANENT")
    visible: Mapped[bool] = mapped_column(nullable=False, server_default="1")
    deleted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    hidden_reason: Mapped[str | None] = mapped_column(nullable=True)
    revision: Mapped[int] = mapped_column(nullable=False, server_default="1")
    current_analysis_id: Mapped[str | None] = mapped_column(nullable=True)
    analysis_stale: Mapped[bool] = mapped_column(nullable=False, server_default="0")
    duplicate_of_id: Mapped[str | None] = mapped_column(nullable=True)


class VideoTag(Base):
    """案例原始标签；case_id与normalized_tag共同标识一行。"""

    __tablename__ = "video_tags"
    __table_args__ = (
        PrimaryKeyConstraint("case_id", "normalized_tag", name="pk_video_tags"),
        Index("ix_video_tags_normalized_tag", "normalized_tag"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_video_tags_case_id_video_cases",
            ondelete="RESTRICT",
        ),
    )

    case_id: Mapped[str] = mapped_column(nullable=False)
    tag: Mapped[str] = mapped_column(nullable=False)
    normalized_tag: Mapped[str] = mapped_column(nullable=False)


class VideoComment(Base):
    """案例评论证据；parent_id保存回复关系，author_hash避免保存原始个人标识。"""

    __tablename__ = "video_comments"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_video_comments"),
        UniqueConstraint(
            "case_id", "external_comment_id", name="uq_video_comments_case_id_external_comment_id"
        ),
        Index("ix_video_comments_case_id_like_count", "case_id", "like_count"),
        Index("ix_video_comments_published_at", "published_at"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_video_comments_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["parent_id"],
            ["video_comments.id"],
            name="fk_video_comments_parent_id_video_comments",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    external_comment_id: Mapped[str] = mapped_column(nullable=False)
    parent_id: Mapped[str | None] = mapped_column(nullable=True)
    author_hash: Mapped[str | None] = mapped_column(nullable=True)
    content: Mapped[str] = mapped_column(nullable=False)
    like_count: Mapped[int] = mapped_column(nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(nullable=True)
    collected_at: Mapped[datetime] = mapped_column(nullable=False)


class TranscriptSegment(Base):
    """带时间定位的字幕片段；case_id与seq限定案例内顺序。"""

    __tablename__ = "transcript_segments"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_transcript_segments"),
        UniqueConstraint("case_id", "seq", name="uq_transcript_segments_case_id_seq"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_transcript_segments_case_id_video_cases",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    seq: Mapped[int] = mapped_column(nullable=False)
    start_ms: Mapped[int] = mapped_column(nullable=False)
    end_ms: Mapped[int] = mapped_column(nullable=False)
    text: Mapped[str] = mapped_column(nullable=False)
    source: Mapped[str] = mapped_column(nullable=False)


class CaseAnalysis(Base):
    """只追加的案例分析；source_case_revision记录输入修订，job_id保留生成来源。"""

    __tablename__ = "case_analyses"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_case_analyses"),
        UniqueConstraint("case_id", "version_no", name="uq_case_analyses_case_id_version_no"),
        Index("ix_case_analyses_case_id_created_at", "case_id", "created_at"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_analyses_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["job_id"],
            ["job_runs.id"],
            name="fk_case_analyses_job_id_job_runs",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    summary: Mapped[str] = mapped_column(nullable=False)
    psychology_json: Mapped[str] = mapped_column(nullable=False)
    evidence_json: Mapped[str] = mapped_column(nullable=False)
    model_provider: Mapped[str] = mapped_column(nullable=False)
    model_name: Mapped[str] = mapped_column(nullable=False)
    prompt_version: Mapped[str] = mapped_column(nullable=False)
    input_hash: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    version_no: Mapped[int] = mapped_column(nullable=False)
    source_case_revision: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    job_id: Mapped[str] = mapped_column(nullable=False)


class ContentCategory(Base):
    """内容分类字典；name唯一，active表示是否参与后续分类。"""

    __tablename__ = "content_categories"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_content_categories"),
        UniqueConstraint("name", name="uq_content_categories_name"),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    name: Mapped[str] = mapped_column(nullable=False)
    definition: Mapped[str] = mapped_column(nullable=False)
    active: Mapped[bool] = mapped_column(nullable=False)


class CaseCategory(Base):
    """某次分析下的案例分类证据；三个关联ID共同标识一行。"""

    __tablename__ = "case_categories"
    __table_args__ = (
        PrimaryKeyConstraint("case_id", "category_id", "analysis_id", name="pk_case_categories"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_categories_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["category_id"],
            ["content_categories.id"],
            name="fk_case_categories_category_id_content_categories",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["analysis_id"],
            ["case_analyses.id"],
            name="fk_case_categories_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
    )

    case_id: Mapped[str] = mapped_column(nullable=False)
    category_id: Mapped[str] = mapped_column(nullable=False)
    confidence: Mapped[float] = mapped_column(nullable=False)
    source: Mapped[str] = mapped_column(nullable=False)
    analysis_id: Mapped[str] = mapped_column(nullable=False)


class CaseTermLabel(Base):
    """案例词标签证据；复合主键和同列UNIQUE均保留，term_id外键归0002。"""

    __tablename__ = "case_term_labels"
    __table_args__ = (
        PrimaryKeyConstraint("case_id", "term_id", "analysis_id", name="pk_case_term_labels"),
        UniqueConstraint(
            "case_id",
            "term_id",
            "analysis_id",
            name="uq_case_term_labels_case_id_term_id_analysis_id",
        ),
        Index("ix_case_term_labels_term_id_case_id", "term_id", "case_id"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_term_labels_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["analysis_id"],
            ["case_analyses.id"],
            name="fk_case_term_labels_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["term_id"],
            ["psych_terms.id"],
            name="fk_case_term_labels_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
    )

    case_id: Mapped[str] = mapped_column(nullable=False)
    term_id: Mapped[str] = mapped_column(nullable=False)
    analysis_id: Mapped[str] = mapped_column(nullable=False)
    confidence: Mapped[float] = mapped_column(nullable=False)
    evidence_json: Mapped[str] = mapped_column(nullable=False)
    source: Mapped[str] = mapped_column(nullable=False)


class CaseRevision(Base):
    """案例修订审计；before_json和after_json保留变更前后快照。"""

    __tablename__ = "case_revisions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_case_revisions"),
        UniqueConstraint("case_id", "revision_no", name="uq_case_revisions_case_id_revision_no"),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_revisions_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_case_revisions_actor_user_id_users",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    revision_no: Mapped[int] = mapped_column(nullable=False)
    before_json: Mapped[str] = mapped_column(nullable=False)
    after_json: Mapped[str] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(nullable=False)
    actor_user_id: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class ChatSession(Base):
    """会话所有权与修订；user_id和guest_device_id由CHECK保证恰好一个。"""

    __tablename__ = "chat_sessions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_chat_sessions"),
        Index("ix_chat_sessions_user_id_updated_at", "user_id", "updated_at"),
        Index(
            "ix_chat_sessions_user_id_deleted_at_updated_at", "user_id", "deleted_at", "updated_at"
        ),
        Index("ix_chat_sessions_guest_device_id_id", "guest_device_id", "id"),
        CheckConstraint(
            "(user_id IS NOT NULL AND guest_device_id IS NULL) OR "
            "(user_id IS NULL AND guest_device_id IS NOT NULL)",
            name="ck_chat_sessions_exactly_one_owner",
        ),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_chat_sessions_user_id_users", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["guest_device_id"],
            ["guest_devices.id"],
            name="fk_chat_sessions_guest_device_id_guest_devices",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["selected_scoring_run_id"],
            ["scoring_runs.id"],
            name="fk_chat_sessions_selected_scoring_run_id_scoring_runs",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    user_id: Mapped[str | None] = mapped_column(nullable=True)
    title: Mapped[str] = mapped_column(nullable=False)
    confirmed_direction_json: Mapped[str | None] = mapped_column(nullable=True)
    selected_scoring_run_id: Mapped[str | None] = mapped_column(nullable=True)
    summary: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    guest_device_id: Mapped[str | None] = mapped_column(nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    revision: Mapped[int] = mapped_column(nullable=False)


class ChatMessage(Base):
    """按sequence_no回放的会话消息；可关联提案或模型调用。"""

    __tablename__ = "chat_messages"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_chat_messages"),
        UniqueConstraint(
            "session_id", "sequence_no", name="uq_chat_messages_session_id_sequence_no"
        ),
        CheckConstraint(_enum_values("role", MessageRole), name="ck_chat_messages_role_values"),
        ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_chat_messages_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["proposal_id"],
            ["ai_proposals.id"],
            name="fk_chat_messages_proposal_id_ai_proposals",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name="fk_chat_messages_model_call_id_model_calls",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    session_id: Mapped[str] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(nullable=False)
    sequence_no: Mapped[int] = mapped_column(nullable=False)
    proposal_id: Mapped[str | None] = mapped_column(nullable=True)
    model_call_id: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class ScriptDocument(Base):
    """会话剧本文档；两个可空版本指针在版本落库后由业务事务维护。"""

    __tablename__ = "script_documents"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_script_documents"),
        UniqueConstraint("session_id", name="uq_script_documents_session_id"),
        ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_script_documents_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["current_version_id"],
            ["script_versions.id"],
            name="fk_script_documents_current_version_id_script_versions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["last_ai_version_id"],
            ["script_versions.id"],
            name="fk_script_documents_last_ai_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    session_id: Mapped[str] = mapped_column(nullable=False)
    title: Mapped[str] = mapped_column(nullable=False)
    current_version_id: Mapped[str | None] = mapped_column(nullable=True)
    last_ai_version_id: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class ScriptVersion(Base):
    """只追加的剧本版本；base_version_id和unified_diff保留修改来路。"""

    __tablename__ = "script_versions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_script_versions"),
        UniqueConstraint("script_id", "version_no", name="uq_script_versions_script_id_version_no"),
        Index("ix_script_versions_base_version_id", "base_version_id"),
        CheckConstraint(
            _enum_values("origin", ScriptOrigin), name="ck_script_versions_origin_values"
        ),
        ForeignKeyConstraint(
            ["script_id"],
            ["script_documents.id"],
            name="fk_script_versions_script_id_script_documents",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["base_version_id"],
            ["script_versions.id"],
            name="fk_script_versions_base_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    script_id: Mapped[str] = mapped_column(nullable=False)
    version_no: Mapped[int] = mapped_column(nullable=False)
    base_version_id: Mapped[str | None] = mapped_column(nullable=True)
    origin: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(nullable=False)
    unified_diff: Mapped[str] = mapped_column(nullable=False)
    content_hash: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class AIProposal(Base):
    """待人工决策的AI提案；based_on_version_id固定提交基线，不覆盖用户版本。"""

    __tablename__ = "ai_proposals"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_ai_proposals"),
        Index("ix_ai_proposals_script_id_status_created_at", "script_id", "status", "created_at"),
        CheckConstraint(
            _enum_values("status", ProposalStatus), name="ck_ai_proposals_status_values"
        ),
        ForeignKeyConstraint(
            ["script_id"],
            ["script_documents.id"],
            name="fk_ai_proposals_script_id_script_documents",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_ai_proposals_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["based_on_version_id"],
            ["script_versions.id"],
            name="fk_ai_proposals_based_on_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    script_id: Mapped[str] = mapped_column(nullable=False)
    session_id: Mapped[str] = mapped_column(nullable=False)
    based_on_version_id: Mapped[str] = mapped_column(nullable=False)
    content: Mapped[str] = mapped_column(nullable=False)
    unified_diff: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    decided_at: Mapped[datetime | None] = mapped_column(nullable=True)


class ProposalDecision(Base):
    """提案唯一决策审计；预期与结果版本记录采纳或拒绝的上下文。"""

    __tablename__ = "proposal_decisions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_proposal_decisions"),
        UniqueConstraint("proposal_id", name="uq_proposal_decisions_proposal_id"),
        ForeignKeyConstraint(
            ["proposal_id"],
            ["ai_proposals.id"],
            name="fk_proposal_decisions_proposal_id_ai_proposals",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["expected_version_id"],
            ["script_versions.id"],
            name="fk_proposal_decisions_expected_version_id_script_versions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["resulting_version_id"],
            ["script_versions.id"],
            name="fk_proposal_decisions_resulting_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    proposal_id: Mapped[str] = mapped_column(nullable=False)
    decision: Mapped[str] = mapped_column(nullable=False)
    expected_version_id: Mapped[str] = mapped_column(nullable=False)
    resulting_version_id: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class ScoringRun(Base):
    """可复现评分头；statistics_set_id必填但FK由0002补建。"""

    __tablename__ = "scoring_runs"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_scoring_runs"),
        ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_scoring_runs_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["category_id"],
            ["content_categories.id"],
            name="fk_scoring_runs_category_id_content_categories",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_scoring_runs_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    session_id: Mapped[str] = mapped_column(nullable=False)
    input_hash: Mapped[str] = mapped_column(nullable=False)
    category_id: Mapped[str] = mapped_column(nullable=False)
    config_version: Mapped[str] = mapped_column(nullable=False)
    statistics_set_id: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class ScoringItem(Base):
    """完整候选评分明细；rank可大于3，term_id外键由0002补建。"""

    __tablename__ = "scoring_items"
    __table_args__ = (
        PrimaryKeyConstraint("run_id", "term_id", name="pk_scoring_items"),
        UniqueConstraint("run_id", "term_id", name="uq_scoring_items_run_id_term_id"),
        ForeignKeyConstraint(
            ["run_id"],
            ["scoring_runs.id"],
            name="fk_scoring_items_run_id_scoring_runs",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["term_id"],
            ["psych_terms.id"],
            name="fk_scoring_items_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
    )

    run_id: Mapped[str] = mapped_column(nullable=False)
    term_id: Mapped[str] = mapped_column(nullable=False)
    category_score: Mapped[float] = mapped_column(nullable=False)
    heat_score: Mapped[float] = mapped_column(nullable=False)
    relevance_score: Mapped[float] = mapped_column(nullable=False)
    total_score: Mapped[float] = mapped_column(nullable=False)
    rank: Mapped[int] = mapped_column(nullable=False)
    explanation_json: Mapped[str] = mapped_column(nullable=False)


class JobRun(Base):
    """幂等后台任务与租约状态；错误详情用于诊断，不实现任务调度。"""

    __tablename__ = "job_runs"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_job_runs"),
        UniqueConstraint(
            "job_type", "idempotency_key", name="uq_job_runs_job_type_idempotency_key"
        ),
        Index("ix_job_runs_status_scheduled_for", "status", "scheduled_for"),
        CheckConstraint(_enum_values("status", JobState), name="ck_job_runs_status_values"),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    job_type: Mapped[str] = mapped_column(nullable=False)
    idempotency_key: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    scheduled_for: Mapped[datetime] = mapped_column(nullable=False)
    attempt: Mapped[int] = mapped_column(nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    error_code: Mapped[str | None] = mapped_column(nullable=True)
    error_detail: Mapped[str | None] = mapped_column(nullable=True)


class JobStep(Base):
    """任务步骤断点；job_id与step_name共同标识步骤，不另建id。"""

    __tablename__ = "job_steps"
    __table_args__ = (
        PrimaryKeyConstraint("job_id", "step_name", name="pk_job_steps"),
        UniqueConstraint("job_id", "step_name", name="uq_job_steps_job_id_step_name"),
        CheckConstraint(
            _enum_values("step_name", PipelineStep), name="ck_job_steps_step_name_values"
        ),
        CheckConstraint(_enum_values("status", JobState), name="ck_job_steps_status_values"),
        ForeignKeyConstraint(
            ["job_id"], ["job_runs.id"], name="fk_job_steps_job_id_job_runs", ondelete="RESTRICT"
        ),
    )

    job_id: Mapped[str] = mapped_column(nullable=False)
    step_name: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    checkpoint_json: Mapped[str | None] = mapped_column(nullable=True)
    attempt: Mapped[int] = mapped_column(nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)


class ModelCall(Base):
    """模型调用的成本审计；usage_event_id关联计量，禁止保存API密钥。"""

    __tablename__ = "model_calls"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_model_calls"),
        Index("ix_model_calls_created_at_provider", "created_at", "provider"),
        Index("ix_model_calls_task_type", "task_type"),
        ForeignKeyConstraint(
            ["usage_event_id"],
            ["usage_events.id"],
            name="fk_model_calls_usage_event_id_usage_events",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    task_type: Mapped[str] = mapped_column(nullable=False)
    provider: Mapped[str] = mapped_column(nullable=False)
    model: Mapped[str] = mapped_column(nullable=False)
    prompt_version: Mapped[str] = mapped_column(nullable=False)
    input_hash: Mapped[str] = mapped_column(nullable=False)
    input_tokens: Mapped[int] = mapped_column(nullable=False)
    output_tokens: Mapped[int] = mapped_column(nullable=False)
    cost_estimate: Mapped[float] = mapped_column(nullable=False)
    latency_ms: Mapped[int] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    usage_event_id: Mapped[str] = mapped_column(nullable=False)
    attempt_no: Mapped[int] = mapped_column(nullable=False)


class QualityMetric(Base):
    """质量指标的窗口观测值；details_json保存补充说明，不进行聚合。"""

    __tablename__ = "quality_metrics"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_quality_metrics"),
        Index("ix_quality_metrics_metric_name_window_end", "metric_name", "window_end"),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    metric_name: Mapped[str] = mapped_column(nullable=False)
    scope: Mapped[str] = mapped_column(nullable=False)
    value: Mapped[float] = mapped_column(nullable=False)
    sample_count: Mapped[int] = mapped_column(nullable=False)
    window_start: Mapped[datetime] = mapped_column(nullable=False)
    window_end: Mapped[datetime] = mapped_column(nullable=False)
    details_json: Mapped[str] = mapped_column(nullable=False)


class User(Base):
    """注册用户身份；仅保存密码哈希，quota_policy_key可空表示未批准配额路线。"""

    __tablename__ = "users"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_users"),
        UniqueConstraint("normalized_email", name="uq_users_normalized_email"),
        CheckConstraint(_enum_values("role", Role), name="ck_users_role_values"),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    normalized_email: Mapped[str] = mapped_column(nullable=False)
    password_hash: Mapped[str] = mapped_column(nullable=False)
    role: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    token_version: Mapped[int] = mapped_column(nullable=False)
    quota_enabled: Mapped[bool] = mapped_column(nullable=False)
    quota_policy_key: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class GuestDevice(Base):
    """游客设备HMAC与计数；限额由调用方传入，本模型不批准公网政策。"""

    __tablename__ = "guest_devices"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_guest_devices"),
        UniqueConstraint("fingerprint_hmac", name="uq_guest_devices_fingerprint_hmac"),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    fingerprint_hmac: Mapped[str] = mapped_column(nullable=False)
    used_count: Mapped[int] = mapped_column(nullable=False)
    reserved_count: Mapped[int] = mapped_column(nullable=False)
    total_limit: Mapped[int] = mapped_column(nullable=False)
    policy_version: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    last_seen_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class UsageEvent(Base):
    """可信主体用量事件；主体CHECK与类型内请求唯一键防止错误归属和重复事件。"""

    __tablename__ = "usage_events"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_usage_events"),
        Index(
            "uq_usage_events_user_id_request_id",
            "user_id",
            "request_id",
            unique=True,
            sqlite_where=text("principal_type = 'USER'"),
        ),
        Index(
            "uq_usage_events_guest_device_id_request_id",
            "guest_device_id",
            "request_id",
            unique=True,
            sqlite_where=text("principal_type = 'GUEST'"),
        ),
        Index(
            "uq_usage_events_request_id",
            "request_id",
            unique=True,
            sqlite_where=text("principal_type = 'SYSTEM'"),
        ),
        Index("ix_usage_events_user_id_created_at", "user_id", "created_at"),
        Index("ix_usage_events_guest_device_id_created_at", "guest_device_id", "created_at"),
        CheckConstraint(
            _enum_values("principal_type", PrincipalType),
            name="ck_usage_events_principal_type_values",
        ),
        CheckConstraint(_enum_values("status", UsageStatus), name="ck_usage_events_status_values"),
        CheckConstraint(
            "(principal_type = 'USER' AND user_id IS NOT NULL AND guest_device_id IS NULL) OR "
            "(principal_type = 'GUEST' AND user_id IS NULL AND guest_device_id IS NOT NULL) OR "
            "(principal_type = 'SYSTEM' AND user_id IS NULL AND guest_device_id IS NULL)",
            name="ck_usage_events_principal_matches_type",
        ),
        ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_usage_events_user_id_users", ondelete="RESTRICT"
        ),
        ForeignKeyConstraint(
            ["guest_device_id"],
            ["guest_devices.id"],
            name="fk_usage_events_guest_device_id_guest_devices",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_usage_events_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    principal_type: Mapped[str] = mapped_column(nullable=False)
    user_id: Mapped[str | None] = mapped_column(nullable=True)
    guest_device_id: Mapped[str | None] = mapped_column(nullable=True)
    session_id: Mapped[str | None] = mapped_column(nullable=True)
    request_id: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    counted_requests: Mapped[int] = mapped_column(nullable=False)
    reserved_tokens: Mapped[int] = mapped_column(nullable=False)
    input_tokens: Mapped[int] = mapped_column(nullable=False)
    output_tokens: Mapped[int] = mapped_column(nullable=False)
    estimated_cost: Mapped[float] = mapped_column(nullable=False)
    policy_version: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class UsageDaily(Base):
    """主体业务日分桶；principal_id为多态键，没有单一父表外键。"""

    __tablename__ = "usage_daily"
    __table_args__ = (
        PrimaryKeyConstraint(
            "principal_type", "principal_id", "business_date", name="pk_usage_daily"
        ),
    )

    principal_type: Mapped[str] = mapped_column(nullable=False)
    principal_id: Mapped[str] = mapped_column(nullable=False)
    business_date: Mapped[str] = mapped_column(nullable=False)
    request_count: Mapped[int] = mapped_column(nullable=False)
    input_tokens: Mapped[int] = mapped_column(nullable=False)
    output_tokens: Mapped[int] = mapped_column(nullable=False)
    estimated_cost: Mapped[float] = mapped_column(nullable=False)


class PsychTerm(Base):
    """正式心理词；ACTIVE必须记录真实批准时间和用户。"""

    __tablename__ = "psych_terms"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_psych_terms"),
        UniqueConstraint("normalized_name", name="uq_psych_terms_normalized_name"),
        CheckConstraint(
            "status IN ('CANDIDATE','ACTIVE','REJECTED','MERGED')",
            name="ck_psych_terms_status_values",
        ),
        CheckConstraint("source IN ('SEED','REVIEW')", name="ck_psych_terms_source_values"),
        CheckConstraint(
            "status <> 'ACTIVE' OR (approved_at IS NOT NULL AND approved_by IS NOT NULL)",
            name="ck_psych_terms_active_approved",
        ),
        ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_psych_terms_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["approved_by"],
            ["users.id"],
            name="fk_psych_terms_approved_by_users",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    canonical_name: Mapped[str] = mapped_column(nullable=False)
    normalized_name: Mapped[str] = mapped_column(nullable=False)
    definition: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    source: Mapped[str] = mapped_column(nullable=False)
    cluster_id: Mapped[str | None] = mapped_column(nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(nullable=True)
    approved_by: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class PsychSynonym(Base):
    """正式词同义词；normalized_alias全表唯一以保证唯一归属。"""

    __tablename__ = "psych_synonyms"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_psych_synonyms"),
        UniqueConstraint("normalized_alias", name="uq_psych_synonyms_normalized_alias"),
        Index("ix_psych_synonyms_term_id", "term_id"),
        ForeignKeyConstraint(
            ["term_id"],
            ["psych_terms.id"],
            name="fk_psych_synonyms_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    term_id: Mapped[str] = mapped_column(nullable=False)
    alias: Mapped[str] = mapped_column(nullable=False)
    normalized_alias: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class TermCluster(Base):
    """归一词簇；linked_term_id只表示已关联的正式词。"""

    __tablename__ = "term_clusters"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_term_clusters"),
        ForeignKeyConstraint(
            ["linked_term_id"],
            ["psych_terms.id"],
            name="fk_term_clusters_linked_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    representative_name: Mapped[str] = mapped_column(nullable=False)
    normalized_key: Mapped[str] = mapped_column(nullable=False)
    linked_term_id: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)
    updated_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class TermClusterMember(Base):
    """词簇表面词成员；词簇和规范表面词共同标识一行。"""

    __tablename__ = "term_cluster_members"
    __table_args__ = (
        PrimaryKeyConstraint("cluster_id", "normalized_form", name="pk_term_cluster_members"),
        UniqueConstraint(
            "cluster_id",
            "normalized_form",
            name="uq_term_cluster_members_cluster_id_normalized_form",
        ),
        ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_term_cluster_members_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
    )

    cluster_id: Mapped[str] = mapped_column(nullable=False)
    surface_form: Mapped[str] = mapped_column(nullable=False)
    normalized_form: Mapped[str] = mapped_column(nullable=False)
    merge_method: Mapped[str] = mapped_column(nullable=False)
    merge_confidence: Mapped[float] = mapped_column(REAL, nullable=False)
    evidence_json: Mapped[str] = mapped_column(nullable=False)


class WeeklyLexiconRun(Base):
    """七天词库任务头；锁定前输入清单字段允许为空。"""

    __tablename__ = "weekly_lexicon_runs"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_weekly_lexicon_runs"),
        UniqueConstraint(
            "week_start",
            "pipeline_version",
            name="uq_weekly_lexicon_runs_week_start_pipeline_version",
        ),
        CheckConstraint(
            "status IN ('PENDING','RUNNING','SUCCESS','FAILED')",
            name="ck_weekly_lexicon_runs_status_values",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    week_start: Mapped[datetime] = mapped_column(nullable=False)
    week_end: Mapped[datetime] = mapped_column(nullable=False)
    pipeline_version: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    source_case_count: Mapped[int | None] = mapped_column(nullable=True)
    input_manifest_hash: Mapped[str | None] = mapped_column(nullable=True)
    input_locked_at: Mapped[datetime | None] = mapped_column(nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(nullable=True)
    error: Mapped[str | None] = mapped_column(nullable=True)


class WeeklyRunInput(Base):
    """周任务冻结输入；保存实际载荷及其案例、修订和分析引用。"""

    __tablename__ = "weekly_run_inputs"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_weekly_run_inputs"),
        UniqueConstraint("run_id", "case_id", name="uq_weekly_run_inputs_run_id_case_id"),
        UniqueConstraint("id", "run_id", "case_id", name="uq_weekly_run_inputs_id_run_id_case_id"),
        CheckConstraint(
            "status IN ('PENDING','SUCCESS','FAILED')",
            name="ck_weekly_run_inputs_status_values",
        ),
        ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_weekly_run_inputs_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_weekly_run_inputs_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["case_revision_id"],
            ["case_revisions.id"],
            name="fk_weekly_run_inputs_case_revision_id_case_revisions",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["analysis_id"],
            ["case_analyses.id"],
            name="fk_weekly_run_inputs_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    run_id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    case_revision_id: Mapped[str] = mapped_column(nullable=False)
    analysis_id: Mapped[str] = mapped_column(nullable=False)
    input_json: Mapped[str] = mapped_column(nullable=False)
    input_hash: Mapped[str] = mapped_column(nullable=False)
    status: Mapped[str] = mapped_column(nullable=False)
    error: Mapped[str | None] = mapped_column(nullable=True)


class ContributionSet(Base):
    """案例某周的完整贡献版本；新修订通过supersedes_set_id串联。"""

    __tablename__ = "contribution_sets"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_contribution_sets"),
        UniqueConstraint(
            "case_id",
            "week_start",
            "revision_no",
            name="uq_contribution_sets_case_id_week_start_revision_no",
        ),
        UniqueConstraint(
            "id",
            "case_id",
            "week_start",
            "source_analysis_id",
            name="uq_contribution_sets_id_case_id_week_start_source_analysis_id",
        ),
        CheckConstraint(
            "status IN ('BUILDING','READY')", name="ck_contribution_sets_status_values"
        ),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_contribution_sets_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["input_item_id"],
            ["weekly_run_inputs.id"],
            name="fk_contribution_sets_input_item_id_weekly_run_inputs",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_analysis_id"],
            ["case_analyses.id"],
            name="fk_contribution_sets_source_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["supersedes_set_id"],
            ["contribution_sets.id"],
            name="fk_contribution_sets_supersedes_set_id_contribution_sets",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    week_start: Mapped[datetime] = mapped_column(nullable=False)
    revision_no: Mapped[int] = mapped_column(nullable=False)
    input_item_id: Mapped[str] = mapped_column(nullable=False)
    source_analysis_id: Mapped[str] = mapped_column(nullable=False)
    normalization_json: Mapped[str] = mapped_column(nullable=False)
    supersedes_set_id: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class FrequencyContribution(Base):
    """贡献版本内的词簇计数；零贡献保留且负数被CHECK拒绝。"""

    __tablename__ = "frequency_contributions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_frequency_contributions"),
        UniqueConstraint(
            "contribution_set_id",
            "cluster_id",
            name="uq_frequency_contributions_contribution_set_id_cluster_id",
        ),
        CheckConstraint(
            "document_present IN (0,1)",
            name="ck_frequency_contributions_document_present_values",
        ),
        CheckConstraint(
            "occurrence_count >= 0",
            name="ck_frequency_contributions_occurrence_count_nonnegative",
        ),
        ForeignKeyConstraint(
            ["contribution_set_id"],
            ["contribution_sets.id"],
            name="fk_frequency_contributions_contribution_set_id_2c47139fb4fc8813",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_frequency_contributions_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_frequency_contributions_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_analysis_id"],
            ["case_analyses.id"],
            name="fk_frequency_contributions_source_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["contribution_set_id", "case_id", "week_start", "source_analysis_id"],
            [
                "contribution_sets.id",
                "contribution_sets.case_id",
                "contribution_sets.week_start",
                "contribution_sets.source_analysis_id",
            ],
            name="fk_frequency_contributions_contribution_set_id_4de336a06de1b98a",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    contribution_set_id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    cluster_id: Mapped[str] = mapped_column(nullable=False)
    week_start: Mapped[datetime] = mapped_column(nullable=False)
    occurrence_count: Mapped[int] = mapped_column(nullable=False)
    document_present: Mapped[int] = mapped_column(nullable=False)
    source_analysis_id: Mapped[str] = mapped_column(nullable=False)


class TermFrequencySnapshot(Base):
    """词簇周快照修订；同周旧修订和零桶都永久保留。"""

    __tablename__ = "term_frequency_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_term_frequency_snapshots"),
        UniqueConstraint(
            "cluster_id",
            "week_start",
            "stats_revision",
            name="uq_term_frequency_snapshots_cluster_id_week_st_1127c2eec88afa73",
        ),
        UniqueConstraint(
            "id",
            "cluster_id",
            "week_start",
            name="uq_term_frequency_snapshots_id_cluster_id_week_start",
        ),
        Index("ix_term_frequency_snapshots_week_start_cluster_id", "week_start", "cluster_id"),
        ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_term_frequency_snapshots_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    cluster_id: Mapped[str] = mapped_column(nullable=False)
    week_start: Mapped[datetime] = mapped_column(nullable=False)
    occurrence_count: Mapped[int] = mapped_column(nullable=False)
    document_count: Mapped[int] = mapped_column(nullable=False)
    representative_name: Mapped[str] = mapped_column(nullable=False)
    computed_at: Mapped[datetime] = mapped_column(nullable=False)
    stats_revision: Mapped[int] = mapped_column(nullable=False)
    eligibility_revision: Mapped[int] = mapped_column(nullable=False)


class StatisticsSet(Base):
    """四周统计集合版本；BUILDING阶段成员清单哈希允许为空。"""

    __tablename__ = "statistics_sets"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_statistics_sets"),
        UniqueConstraint(
            "window_start",
            "window_end",
            "stats_revision",
            name="uq_statistics_sets_window_start_window_end_stats_revision",
        ),
        CheckConstraint(
            "status IN ('BUILDING','PUBLISHED')", name="ck_statistics_sets_status_values"
        ),
        ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_statistics_sets_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    run_id: Mapped[str] = mapped_column(nullable=False)
    window_start: Mapped[datetime] = mapped_column(nullable=False)
    window_end: Mapped[datetime] = mapped_column(nullable=False)
    stats_revision: Mapped[int] = mapped_column(nullable=False)
    eligibility_revision: Mapped[int] = mapped_column(nullable=False)
    rules_json: Mapped[str] = mapped_column(nullable=False)
    manifest_hash: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class StatisticsSetCase(Base):
    """统计集合对案例周桶选择的完整贡献版本。"""

    __tablename__ = "statistics_set_cases"
    __table_args__ = (
        PrimaryKeyConstraint(
            "statistics_set_id", "case_id", "week_start", name="pk_statistics_set_cases"
        ),
        ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_statistics_set_cases_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_statistics_set_cases_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["contribution_set_id"],
            ["contribution_sets.id"],
            name="fk_statistics_set_cases_contribution_set_id_contribution_sets",
            ondelete="RESTRICT",
        ),
    )

    statistics_set_id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    week_start: Mapped[datetime] = mapped_column(nullable=False)
    contribution_set_id: Mapped[str] = mapped_column(nullable=False)
    eligible: Mapped[int] = mapped_column(nullable=False)
    exclusion_reason: Mapped[str | None] = mapped_column(nullable=True)


class StatisticsSetSnapshot(Base):
    """统计集合的精确快照链接；ID、词簇和周桶必须共同匹配。"""

    __tablename__ = "statistics_set_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint(
            "statistics_set_id",
            "cluster_id",
            "week_start",
            name="pk_statistics_set_snapshots",
        ),
        ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_statistics_set_snapshots_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_statistics_set_snapshots_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["snapshot_id"],
            ["term_frequency_snapshots.id"],
            name="fk_statistics_set_snapshots_snapshot_id_term_f_022725a602c9d7dc",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["snapshot_id", "cluster_id", "week_start"],
            [
                "term_frequency_snapshots.id",
                "term_frequency_snapshots.cluster_id",
                "term_frequency_snapshots.week_start",
            ],
            name="fk_statistics_set_snapshots_snapshot_id_cluste_a51704890fc390b3",
            ondelete="RESTRICT",
        ),
    )

    statistics_set_id: Mapped[str] = mapped_column(nullable=False)
    cluster_id: Mapped[str] = mapped_column(nullable=False)
    week_start: Mapped[datetime] = mapped_column(nullable=False)
    snapshot_id: Mapped[str] = mapped_column(nullable=False)


class RawTermExtraction(Base):
    """原始词提取证据；复合FK保证绑定同一周任务和案例输入。"""

    __tablename__ = "raw_term_extractions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_raw_term_extractions"),
        Index("ix_raw_term_extractions_run_id_normalized_form", "run_id", "normalized_form"),
        Index("ix_raw_term_extractions_case_id", "case_id"),
        ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_raw_term_extractions_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_raw_term_extractions_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["input_item_id"],
            ["weekly_run_inputs.id"],
            name="fk_raw_term_extractions_input_item_id_weekly_run_inputs",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name="fk_raw_term_extractions_model_call_id_model_calls",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["input_item_id", "run_id", "case_id"],
            ["weekly_run_inputs.id", "weekly_run_inputs.run_id", "weekly_run_inputs.case_id"],
            name="fk_raw_term_extractions_input_item_id_run_id_c_90331b93c6f68932",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    run_id: Mapped[str] = mapped_column(nullable=False)
    case_id: Mapped[str] = mapped_column(nullable=False)
    input_item_id: Mapped[str] = mapped_column(nullable=False)
    surface_form: Mapped[str] = mapped_column(nullable=False)
    normalized_form: Mapped[str] = mapped_column(nullable=False)
    count: Mapped[int] = mapped_column(nullable=False)
    confidence: Mapped[float] = mapped_column(REAL, nullable=False)
    evidence_json: Mapped[str] = mapped_column(nullable=False)
    model_call_id: Mapped[str] = mapped_column(nullable=False)


class LexiconCandidate(Base):
    """词库候选版本；statistics_set_id锁定生成时的四周统计集合。"""

    __tablename__ = "lexicon_candidates"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_lexicon_candidates"),
        UniqueConstraint(
            "run_id",
            "cluster_id",
            "statistics_set_id",
            name="uq_lexicon_candidates_run_id_cluster_id_statistics_set_id",
        ),
        UniqueConstraint(
            "id", "statistics_set_id", name="uq_lexicon_candidates_id_statistics_set_id"
        ),
        Index("ix_lexicon_candidates_status_created_at", "status", "created_at"),
        CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','OBSERVING')",
            name="ck_lexicon_candidates_status_values",
        ),
        ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_lexicon_candidates_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_lexicon_candidates_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_lexicon_candidates_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["supersedes_candidate_id"],
            ["lexicon_candidates.id"],
            name="fk_lexicon_candidates_supersedes_candidate_id_c08e09e6c297cfcd",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    run_id: Mapped[str] = mapped_column(nullable=False)
    cluster_id: Mapped[str] = mapped_column(nullable=False)
    proposed_name: Mapped[str] = mapped_column(nullable=False)
    four_week_occurrences: Mapped[int] = mapped_column(nullable=False)
    four_week_documents: Mapped[int] = mapped_column(nullable=False)
    active_weeks: Mapped[int] = mapped_column(nullable=False)
    stability_score: Mapped[float] = mapped_column(REAL, nullable=False)
    statistics_set_id: Mapped[str] = mapped_column(nullable=False)
    supersedes_candidate_id: Mapped[str | None] = mapped_column(nullable=True)
    status: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False, server_default=_UTC_NOW)


class LexiconReview(Base):
    """候选的一次最终审核；reviewer必须是已存在注册用户。"""

    __tablename__ = "lexicon_reviews"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="pk_lexicon_reviews"),
        UniqueConstraint("candidate_id", name="uq_lexicon_reviews_candidate_id"),
        CheckConstraint(
            "decision IN ('APPROVED','REJECTED')", name="ck_lexicon_reviews_decision_values"
        ),
        ForeignKeyConstraint(
            ["candidate_id"],
            ["lexicon_candidates.id"],
            name="fk_lexicon_reviews_candidate_id_lexicon_candidates",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["resulting_term_id"],
            ["psych_terms.id"],
            name="fk_lexicon_reviews_resulting_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_lexicon_reviews_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["candidate_id", "statistics_set_id"],
            ["lexicon_candidates.id", "lexicon_candidates.statistics_set_id"],
            name="fk_lexicon_reviews_candidate_id_statistics_set_3f3fe4598de05af3",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["reviewer"],
            ["users.id"],
            name="fk_lexicon_reviews_reviewer_users",
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[str] = mapped_column(nullable=False)
    candidate_id: Mapped[str] = mapped_column(nullable=False)
    decision: Mapped[str] = mapped_column(nullable=False)
    reviewer: Mapped[str] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(nullable=False)
    reviewed_at: Mapped[datetime] = mapped_column(nullable=False)
    resulting_term_id: Mapped[str | None] = mapped_column(nullable=True)
    statistics_set_id: Mapped[str] = mapped_column(nullable=False)
