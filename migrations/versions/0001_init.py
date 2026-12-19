"""卡02a基线：25表及§9.8.2标记0001的全部物理对象。

0001与0002构成连续安装单元，期间禁止业务写入。0002须先检查
case_term_labels/scoring_runs/scoring_items三表为空，任一非空中止；
三处跨卡FK只在0002创建，本迁移不创建词库或统计空壳。
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0001_init"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """创建冻结基线，不导入当前ORM或领域枚举，写入目标数据库。"""
    # SQLite允许CREATE声明尚未创建的卡内父表；先建实体再建关联表，
    # 全部25表完成后才允许测试写入，循环指针从NULL开始回填。
    # 全程保持foreign_keys=ON，不借关闭校验绕过循环引用。
    op.create_table(
        "users",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("normalized_email", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("token_version", sa.Integer(), nullable=False),
        sa.Column("quota_enabled", sa.Boolean(), nullable=False),
        sa.Column("quota_policy_key", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("normalized_email", name="uq_users_normalized_email"),
        sa.CheckConstraint("role IN ('USER','ADMIN')", name="ck_users_role_values"),
    )
    op.create_table(
        "guest_devices",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("fingerprint_hmac", sa.Text(), nullable=False),
        sa.Column("used_count", sa.Integer(), nullable=False),
        sa.Column("reserved_count", sa.Integer(), nullable=False),
        sa.Column("total_limit", sa.Integer(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column(
            "last_seen_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_guest_devices"),
        sa.UniqueConstraint("fingerprint_hmac", name="uq_guest_devices_fingerprint_hmac"),
    )
    op.create_table(
        "job_runs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("job_type", sa.Text(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("scheduled_for", sa.Text(), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("lease_until", sa.Text(), nullable=True),
        sa.Column("started_at", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.Text(), nullable=True),
        sa.Column("error_code", sa.Text(), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_job_runs"),
        sa.UniqueConstraint(
            "job_type", "idempotency_key", name="uq_job_runs_job_type_idempotency_key"
        ),
        sa.CheckConstraint(
            "status IN ('RUNNING','SUCCESS','FAILED','RESUMED')", name="ck_job_runs_status_values"
        ),
    )
    op.create_index("ix_job_runs_status_scheduled_for", "job_runs", ["status", "scheduled_for"])
    op.create_table(
        "content_categories",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_content_categories"),
        sa.UniqueConstraint("name", name="uq_content_categories_name"),
    )
    op.create_table(
        "video_cases",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("canonical_url", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("author", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("transcript", sa.Text(), nullable=True),
        sa.Column("transcript_source", sa.Text(), nullable=True),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("collected_at", sa.Text(), nullable=False),
        sa.Column("views", sa.Integer(), nullable=True),
        sa.Column("likes", sa.Integer(), nullable=True),
        sa.Column("content_hash", sa.Text(), nullable=True),
        sa.Column("raw_metadata_json", sa.Text(), nullable=True),
        sa.Column("retention", sa.Text(), nullable=False, server_default="PERMANENT"),
        sa.Column("visible", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("deleted_at", sa.Text(), nullable=True),
        sa.Column("hidden_reason", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("current_analysis_id", sa.Text(), nullable=True),
        sa.Column("analysis_stale", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("duplicate_of_id", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_video_cases"),
        sa.UniqueConstraint("platform", "external_id", name="uq_video_cases_platform_external_id"),
        sa.UniqueConstraint("canonical_url", name="uq_video_cases_canonical_url"),
        sa.CheckConstraint(
            "deleted_at IS NULL OR visible = 0", name="ck_video_cases_deleted_hidden"
        ),
        sa.ForeignKeyConstraint(
            ["current_analysis_id"],
            ["case_analyses.id"],
            name="fk_video_cases_current_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["duplicate_of_id"],
            ["video_cases.id"],
            name="fk_video_cases_duplicate_of_id_video_cases",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_video_cases_collected_at", "video_cases", ["collected_at"])
    op.create_index("ix_video_cases_published_at", "video_cases", ["published_at"])
    op.create_index("ix_video_cases_content_hash", "video_cases", ["content_hash"])
    op.create_index(
        "ix_video_cases_visible_deleted_at_collected_at",
        "video_cases",
        ["visible", "deleted_at", "collected_at"],
    )
    op.create_index("ix_video_cases_platform_views_id", "video_cases", ["platform", "views", "id"])
    op.create_table(
        "case_analyses",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("psychology_json", sa.Text(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("model_provider", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("source_case_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_case_analyses"),
        sa.UniqueConstraint("case_id", "version_no", name="uq_case_analyses_case_id_version_no"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_analyses_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["job_runs.id"],
            name="fk_case_analyses_job_id_job_runs",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_case_analyses_case_id_created_at", "case_analyses", ["case_id", "created_at"]
    )
    op.create_table(
        "case_revisions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("before_json", sa.Text(), nullable=False),
        sa.Column("after_json", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_user_id", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_case_revisions"),
        sa.UniqueConstraint("case_id", "revision_no", name="uq_case_revisions_case_id_revision_no"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_revisions_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["actor_user_id"],
            ["users.id"],
            name="fk_case_revisions_actor_user_id_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "video_tags",
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("tag", sa.Text(), nullable=False),
        sa.Column("normalized_tag", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("case_id", "normalized_tag", name="pk_video_tags"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_video_tags_case_id_video_cases",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_video_tags_normalized_tag", "video_tags", ["normalized_tag"])
    op.create_table(
        "video_comments",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("external_comment_id", sa.Text(), nullable=False),
        sa.Column("parent_id", sa.Text(), nullable=True),
        sa.Column("author_hash", sa.Text(), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("like_count", sa.Integer(), nullable=False),
        sa.Column("published_at", sa.Text(), nullable=True),
        sa.Column("collected_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_video_comments"),
        sa.UniqueConstraint(
            "case_id", "external_comment_id", name="uq_video_comments_case_id_external_comment_id"
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_video_comments_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["video_comments.id"],
            name="fk_video_comments_parent_id_video_comments",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_video_comments_case_id_like_count", "video_comments", ["case_id", "like_count"]
    )
    op.create_index("ix_video_comments_published_at", "video_comments", ["published_at"])
    op.create_table(
        "transcript_segments",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_transcript_segments"),
        sa.UniqueConstraint("case_id", "seq", name="uq_transcript_segments_case_id_seq"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_transcript_segments_case_id_video_cases",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "case_categories",
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("category_id", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("analysis_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("case_id", "category_id", "analysis_id", name="pk_case_categories"),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_categories_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["content_categories.id"],
            name="fk_case_categories_category_id_content_categories",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["case_analyses.id"],
            name="fk_case_categories_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "case_term_labels",
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("term_id", sa.Text(), nullable=False),
        sa.Column("analysis_id", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("case_id", "term_id", "analysis_id", name="pk_case_term_labels"),
        sa.UniqueConstraint(
            "case_id",
            "term_id",
            "analysis_id",
            name="uq_case_term_labels_case_id_term_id_analysis_id",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_case_term_labels_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["case_analyses.id"],
            name="fk_case_term_labels_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_case_term_labels_term_id_case_id", "case_term_labels", ["term_id", "case_id"]
    )
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("confirmed_direction_json", sa.Text(), nullable=True),
        sa.Column("selected_scoring_run_id", sa.Text(), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column(
            "updated_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column("guest_device_id", sa.Text(), nullable=True),
        sa.Column("deleted_at", sa.Text(), nullable=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_chat_sessions"),
        sa.CheckConstraint(
            "(user_id IS NOT NULL AND guest_device_id IS NULL) OR "
            "(user_id IS NULL AND guest_device_id IS NOT NULL)",
            name="ck_chat_sessions_exactly_one_owner",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_chat_sessions_user_id_users", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["guest_device_id"],
            ["guest_devices.id"],
            name="fk_chat_sessions_guest_device_id_guest_devices",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["selected_scoring_run_id"],
            ["scoring_runs.id"],
            name="fk_chat_sessions_selected_scoring_run_id_scoring_runs",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_chat_sessions_user_id_updated_at", "chat_sessions", ["user_id", "updated_at"]
    )
    op.create_index(
        "ix_chat_sessions_user_id_deleted_at_updated_at",
        "chat_sessions",
        ["user_id", "deleted_at", "updated_at"],
    )
    op.create_index(
        "ix_chat_sessions_guest_device_id_id", "chat_sessions", ["guest_device_id", "id"]
    )
    op.create_table(
        "script_documents",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("current_version_id", sa.Text(), nullable=True),
        sa.Column("last_ai_version_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column(
            "updated_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_script_documents"),
        sa.UniqueConstraint("session_id", name="uq_script_documents_session_id"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_script_documents_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["current_version_id"],
            ["script_versions.id"],
            name="fk_script_documents_current_version_id_script_versions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["last_ai_version_id"],
            ["script_versions.id"],
            name="fk_script_documents_last_ai_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "script_versions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("script_id", sa.Text(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("base_version_id", sa.Text(), nullable=True),
        sa.Column("origin", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("unified_diff", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_script_versions"),
        sa.UniqueConstraint(
            "script_id", "version_no", name="uq_script_versions_script_id_version_no"
        ),
        sa.CheckConstraint(
            "origin IN ('INITIAL','USER_EDIT','AI_ACCEPT')", name="ck_script_versions_origin_values"
        ),
        sa.ForeignKeyConstraint(
            ["script_id"],
            ["script_documents.id"],
            name="fk_script_versions_script_id_script_documents",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["base_version_id"],
            ["script_versions.id"],
            name="fk_script_versions_base_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_script_versions_base_version_id", "script_versions", ["base_version_id"])
    op.create_table(
        "ai_proposals",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("script_id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("based_on_version_id", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("unified_diff", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column("decided_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_ai_proposals"),
        sa.CheckConstraint(
            "status IN ('PENDING','ACCEPTED','REJECTED','SUPERSEDED')",
            name="ck_ai_proposals_status_values",
        ),
        sa.ForeignKeyConstraint(
            ["script_id"],
            ["script_documents.id"],
            name="fk_ai_proposals_script_id_script_documents",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_ai_proposals_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["based_on_version_id"],
            ["script_versions.id"],
            name="fk_ai_proposals_based_on_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_ai_proposals_script_id_status_created_at",
        "ai_proposals",
        ["script_id", "status", "created_at"],
    )
    op.create_table(
        "proposal_decisions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("proposal_id", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("expected_version_id", sa.Text(), nullable=False),
        sa.Column("resulting_version_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_proposal_decisions"),
        sa.UniqueConstraint("proposal_id", name="uq_proposal_decisions_proposal_id"),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["ai_proposals.id"],
            name="fk_proposal_decisions_proposal_id_ai_proposals",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["expected_version_id"],
            ["script_versions.id"],
            name="fk_proposal_decisions_expected_version_id_script_versions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["resulting_version_id"],
            ["script_versions.id"],
            name="fk_proposal_decisions_resulting_version_id_script_versions",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "scoring_runs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("category_id", sa.Text(), nullable=False),
        sa.Column("config_version", sa.Text(), nullable=False),
        sa.Column("statistics_set_id", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_scoring_runs"),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_scoring_runs_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["content_categories.id"],
            name="fk_scoring_runs_category_id_content_categories",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "scoring_items",
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("term_id", sa.Text(), nullable=False),
        sa.Column("category_score", sa.Float(), nullable=False),
        sa.Column("heat_score", sa.Float(), nullable=False),
        sa.Column("relevance_score", sa.Float(), nullable=False),
        sa.Column("total_score", sa.Float(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("explanation_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("run_id", "term_id", name="pk_scoring_items"),
        sa.UniqueConstraint("run_id", "term_id", name="uq_scoring_items_run_id_term_id"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["scoring_runs.id"],
            name="fk_scoring_items_run_id_scoring_runs",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "usage_events",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("principal_type", sa.Text(), nullable=False),
        sa.Column("user_id", sa.Text(), nullable=True),
        sa.Column("guest_device_id", sa.Text(), nullable=True),
        sa.Column("session_id", sa.Text(), nullable=True),
        sa.Column("request_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("counted_requests", sa.Integer(), nullable=False),
        sa.Column("reserved_tokens", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("estimated_cost", sa.Float(), nullable=False),
        sa.Column("policy_version", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_usage_events"),
        sa.UniqueConstraint(
            "principal_type", "request_id", name="uq_usage_events_principal_type_request_id"
        ),
        sa.CheckConstraint(
            "principal_type IN ('USER','GUEST','SYSTEM')",
            name="ck_usage_events_principal_type_values",
        ),
        sa.CheckConstraint(
            "status IN ('RESERVED','SETTLED','RELEASED')", name="ck_usage_events_status_values"
        ),
        sa.CheckConstraint(
            "(principal_type = 'USER' AND user_id IS NOT NULL AND guest_device_id IS NULL) OR "
            "(principal_type = 'GUEST' AND user_id IS NULL AND guest_device_id IS NOT NULL) OR "
            "(principal_type = 'SYSTEM' AND user_id IS NULL AND guest_device_id IS NULL)",
            name="ck_usage_events_principal_matches_type",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_usage_events_user_id_users", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["guest_device_id"],
            ["guest_devices.id"],
            name="fk_usage_events_guest_device_id_guest_devices",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_usage_events_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_usage_events_user_id_created_at", "usage_events", ["user_id", "created_at"])
    op.create_index(
        "ix_usage_events_guest_device_id_created_at",
        "usage_events",
        ["guest_device_id", "created_at"],
    )
    op.create_table(
        "model_calls",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("task_type", sa.Text(), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("prompt_version", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_estimate", sa.Float(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.Column("usage_event_id", sa.Text(), nullable=False),
        sa.Column("attempt_no", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_model_calls"),
        sa.ForeignKeyConstraint(
            ["usage_event_id"],
            ["usage_events.id"],
            name="fk_model_calls_usage_event_id_usage_events",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_model_calls_created_at_provider", "model_calls", ["created_at", "provider"])
    op.create_index("ix_model_calls_task_type", "model_calls", ["task_type"])
    op.create_table(
        "chat_messages",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("session_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("sequence_no", sa.Integer(), nullable=False),
        sa.Column("proposal_id", sa.Text(), nullable=True),
        sa.Column("model_call_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.Text(),
            nullable=False,
            server_default=sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))"),
        ),
        sa.PrimaryKeyConstraint("id", name="pk_chat_messages"),
        sa.UniqueConstraint(
            "session_id", "sequence_no", name="uq_chat_messages_session_id_sequence_no"
        ),
        sa.CheckConstraint(
            "role IN ('USER','ASSISTANT','SYSTEM')", name="ck_chat_messages_role_values"
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["chat_sessions.id"],
            name="fk_chat_messages_session_id_chat_sessions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["proposal_id"],
            ["ai_proposals.id"],
            name="fk_chat_messages_proposal_id_ai_proposals",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name="fk_chat_messages_model_call_id_model_calls",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "job_steps",
        sa.Column("job_id", sa.Text(), nullable=False),
        sa.Column("step_name", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("checkpoint_json", sa.Text(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("started_at", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("job_id", "step_name", name="pk_job_steps"),
        sa.UniqueConstraint("job_id", "step_name", name="uq_job_steps_job_id_step_name"),
        sa.CheckConstraint(
            "step_name IN ('COLLECT','TRANSCRIPT','ANALYZE',"
            "'EXTRACT','NORMALIZE','AGGREGATE','CANDIDATE_GEN')",
            name="ck_job_steps_step_name_values",
        ),
        sa.CheckConstraint(
            "status IN ('RUNNING','SUCCESS','FAILED','RESUMED')", name="ck_job_steps_status_values"
        ),
        sa.ForeignKeyConstraint(
            ["job_id"], ["job_runs.id"], name="fk_job_steps_job_id_job_runs", ondelete="RESTRICT"
        ),
    )
    op.create_table(
        "quality_metrics",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("metric_name", sa.Text(), nullable=False),
        sa.Column("scope", sa.Text(), nullable=False),
        sa.Column("value", sa.Float(), nullable=False),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("window_start", sa.Text(), nullable=False),
        sa.Column("window_end", sa.Text(), nullable=False),
        sa.Column("details_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_quality_metrics"),
    )
    op.create_index(
        "ix_quality_metrics_metric_name_window_end",
        "quality_metrics",
        ["metric_name", "window_end"],
    )
    op.create_table(
        "usage_daily",
        sa.Column("principal_type", sa.Text(), nullable=False),
        sa.Column("principal_id", sa.Text(), nullable=False),
        sa.Column("business_date", sa.Text(), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("estimated_cost", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint(
            "principal_type", "principal_id", "business_date", name="pk_usage_daily"
        ),
    )


def downgrade() -> None:
    """schema 可逆，不承诺保留业务数据。"""
    # 逆创建顺序清理本卡对象；验收是空schema生命周期，不承诺数据存活。
    op.drop_table("usage_daily")
    op.drop_table("quality_metrics")
    op.drop_table("job_steps")
    op.drop_table("chat_messages")
    op.drop_table("model_calls")
    op.drop_table("usage_events")
    op.drop_table("scoring_items")
    op.drop_table("scoring_runs")
    op.drop_table("proposal_decisions")
    op.drop_table("ai_proposals")
    op.drop_table("script_versions")
    op.drop_table("script_documents")
    op.drop_table("chat_sessions")
    op.drop_table("case_term_labels")
    op.drop_table("case_categories")
    op.drop_table("transcript_segments")
    op.drop_table("video_comments")
    op.drop_table("video_tags")
    op.drop_table("case_revisions")
    op.drop_table("case_analyses")
    op.drop_table("video_cases")
    op.drop_table("content_categories")
    op.drop_table("job_runs")
    op.drop_table("guest_devices")
    op.drop_table("users")
