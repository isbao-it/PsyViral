"""卡02b词库统计表及三条跨卡外键。"""

import sqlalchemy as sa
from alembic import context, op

revision: str = "0002_lexicon_statistics"
down_revision: str = "0001_init"
branch_labels: str | None = None
depends_on: str | None = None

UTC_NOW = sa.text("(strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))")
CHILD_TABLES = ("case_term_labels", "scoring_runs", "scoring_items")


def _online_connection() -> sa.Connection:
    """取得在线连接并拒绝无法执行安全预检的迁移入口。"""
    if context.is_offline_mode():
        raise RuntimeError("0002 requires online preflight")
    connection = op.get_bind()
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
        raise RuntimeError("0002 requires foreign_keys=1")
    return connection


def _preflight_empty_children(connection: sa.Connection) -> None:
    """一次读取三表计数，任何非空都在建表前稳定中止。"""
    counts = {
        table: connection.exec_driver_sql(f'SELECT count(*) FROM "{table}"').scalar_one()
        for table in CHILD_TABLES
    }
    if any(counts.values()):
        detail = ",".join(f"{table}={counts[table]}" for table in CHILD_TABLES)
        raise RuntimeError(f"CARD02B_NONEMPTY_CHILDREN {detail}")


def _verify_foreign_keys(connection: sa.Connection) -> None:
    """迁移结束前确认外键仍开启且全库无悬空引用。"""
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
        raise RuntimeError("0002 requires foreign_keys=1")
    violations = connection.exec_driver_sql("PRAGMA foreign_key_check").all()
    if violations:
        raise RuntimeError(f"CARD02B_FOREIGN_KEY_CHECK {violations}")


def upgrade() -> None:
    """创建15表并保真重建三张空子表，补齐跨卡FK。"""
    connection = _online_connection()
    _preflight_empty_children(connection)

    op.create_table(
        "weekly_lexicon_runs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("week_start", sa.Text(), nullable=False),
        sa.Column("week_end", sa.Text(), nullable=False),
        sa.Column("pipeline_version", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("source_case_count", sa.Integer(), nullable=True),
        sa.Column("input_manifest_hash", sa.Text(), nullable=True),
        sa.Column("input_locked_at", sa.Text(), nullable=True),
        sa.Column("started_at", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_weekly_lexicon_runs"),
        sa.UniqueConstraint(
            "week_start",
            "pipeline_version",
            name="uq_weekly_lexicon_runs_week_start_pipeline_version",
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','RUNNING','SUCCESS','FAILED')",
            name="ck_weekly_lexicon_runs_status_values",
        ),
    )
    # 两表循环引用没有普通拓扑序；同组建完前不执行DML。
    op.create_table(
        "term_clusters",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("representative_name", sa.Text(), nullable=False),
        sa.Column("normalized_key", sa.Text(), nullable=False),
        sa.Column("linked_term_id", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.Column("updated_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.PrimaryKeyConstraint("id", name="pk_term_clusters"),
        sa.ForeignKeyConstraint(
            ["linked_term_id"],
            ["psych_terms.id"],
            name="fk_term_clusters_linked_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "psych_terms",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("canonical_name", sa.Text(), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.Column("definition", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("cluster_id", sa.Text(), nullable=True),
        sa.Column("approved_at", sa.Text(), nullable=True),
        sa.Column("approved_by", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.PrimaryKeyConstraint("id", name="pk_psych_terms"),
        sa.UniqueConstraint("normalized_name", name="uq_psych_terms_normalized_name"),
        sa.CheckConstraint(
            "status IN ('CANDIDATE','ACTIVE','REJECTED','MERGED')",
            name="ck_psych_terms_status_values",
        ),
        sa.CheckConstraint("source IN ('SEED','REVIEW')", name="ck_psych_terms_source_values"),
        sa.CheckConstraint(
            "status <> 'ACTIVE' OR (approved_at IS NOT NULL AND approved_by IS NOT NULL)",
            name="ck_psych_terms_active_approved",
        ),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_psych_terms_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"],
            ["users.id"],
            name="fk_psych_terms_approved_by_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "psych_synonyms",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("term_id", sa.Text(), nullable=False),
        sa.Column("alias", sa.Text(), nullable=False),
        sa.Column("normalized_alias", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.PrimaryKeyConstraint("id", name="pk_psych_synonyms"),
        sa.UniqueConstraint("normalized_alias", name="uq_psych_synonyms_normalized_alias"),
        sa.ForeignKeyConstraint(
            ["term_id"],
            ["psych_terms.id"],
            name="fk_psych_synonyms_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_psych_synonyms_term_id", "psych_synonyms", ["term_id"])
    op.create_table(
        "term_cluster_members",
        sa.Column("cluster_id", sa.Text(), nullable=False),
        sa.Column("surface_form", sa.Text(), nullable=False),
        sa.Column("normalized_form", sa.Text(), nullable=False),
        sa.Column("merge_method", sa.Text(), nullable=False),
        sa.Column("merge_confidence", sa.REAL(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("cluster_id", "normalized_form", name="pk_term_cluster_members"),
        sa.UniqueConstraint(
            "cluster_id",
            "normalized_form",
            name="uq_term_cluster_members_cluster_id_normalized_form",
        ),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_term_cluster_members_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "weekly_run_inputs",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("case_revision_id", sa.Text(), nullable=False),
        sa.Column("analysis_id", sa.Text(), nullable=False),
        sa.Column("input_json", sa.Text(), nullable=False),
        sa.Column("input_hash", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_weekly_run_inputs"),
        sa.UniqueConstraint("run_id", "case_id", name="uq_weekly_run_inputs_run_id_case_id"),
        sa.UniqueConstraint(
            "id", "run_id", "case_id", name="uq_weekly_run_inputs_id_run_id_case_id"
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','SUCCESS','FAILED')",
            name="ck_weekly_run_inputs_status_values",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_weekly_run_inputs_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_weekly_run_inputs_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_revision_id"],
            ["case_revisions.id"],
            name="fk_weekly_run_inputs_case_revision_id_case_revisions",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["analysis_id"],
            ["case_analyses.id"],
            name="fk_weekly_run_inputs_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "contribution_sets",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("week_start", sa.Text(), nullable=False),
        sa.Column("revision_no", sa.Integer(), nullable=False),
        sa.Column("input_item_id", sa.Text(), nullable=False),
        sa.Column("source_analysis_id", sa.Text(), nullable=False),
        sa.Column("normalization_json", sa.Text(), nullable=False),
        sa.Column("supersedes_set_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.PrimaryKeyConstraint("id", name="pk_contribution_sets"),
        sa.UniqueConstraint(
            "case_id",
            "week_start",
            "revision_no",
            name="uq_contribution_sets_case_id_week_start_revision_no",
        ),
        sa.UniqueConstraint(
            "id",
            "case_id",
            "week_start",
            "source_analysis_id",
            name="uq_contribution_sets_id_case_id_week_start_source_analysis_id",
        ),
        sa.CheckConstraint(
            "status IN ('BUILDING','READY')", name="ck_contribution_sets_status_values"
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_contribution_sets_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["input_item_id"],
            ["weekly_run_inputs.id"],
            name="fk_contribution_sets_input_item_id_weekly_run_inputs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_analysis_id"],
            ["case_analyses.id"],
            name="fk_contribution_sets_source_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["supersedes_set_id"],
            ["contribution_sets.id"],
            name="fk_contribution_sets_supersedes_set_id_contribution_sets",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "frequency_contributions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("contribution_set_id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("cluster_id", sa.Text(), nullable=False),
        sa.Column("week_start", sa.Text(), nullable=False),
        sa.Column("occurrence_count", sa.Integer(), nullable=False),
        sa.Column("document_present", sa.Integer(), nullable=False),
        sa.Column("source_analysis_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_frequency_contributions"),
        sa.UniqueConstraint(
            "contribution_set_id",
            "cluster_id",
            name="uq_frequency_contributions_contribution_set_id_cluster_id",
        ),
        sa.CheckConstraint(
            "document_present IN (0,1)",
            name="ck_frequency_contributions_document_present_values",
        ),
        sa.CheckConstraint(
            "occurrence_count >= 0",
            name="ck_frequency_contributions_occurrence_count_nonnegative",
        ),
        sa.ForeignKeyConstraint(
            ["contribution_set_id"],
            ["contribution_sets.id"],
            name="fk_frequency_contributions_contribution_set_id_2c47139fb4fc8813",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_frequency_contributions_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_frequency_contributions_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_analysis_id"],
            ["case_analyses.id"],
            name="fk_frequency_contributions_source_analysis_id_case_analyses",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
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
    op.create_table(
        "term_frequency_snapshots",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("cluster_id", sa.Text(), nullable=False),
        sa.Column("week_start", sa.Text(), nullable=False),
        sa.Column("occurrence_count", sa.Integer(), nullable=False),
        sa.Column("document_count", sa.Integer(), nullable=False),
        sa.Column("representative_name", sa.Text(), nullable=False),
        sa.Column("computed_at", sa.Text(), nullable=False),
        sa.Column("stats_revision", sa.Integer(), nullable=False),
        sa.Column("eligibility_revision", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_term_frequency_snapshots"),
        sa.UniqueConstraint(
            "cluster_id",
            "week_start",
            "stats_revision",
            name="uq_term_frequency_snapshots_cluster_id_week_st_1127c2eec88afa73",
        ),
        sa.UniqueConstraint(
            "id",
            "cluster_id",
            "week_start",
            name="uq_term_frequency_snapshots_id_cluster_id_week_start",
        ),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_term_frequency_snapshots_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_term_frequency_snapshots_week_start_cluster_id",
        "term_frequency_snapshots",
        ["week_start", "cluster_id"],
    )
    op.create_table(
        "statistics_sets",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("window_start", sa.Text(), nullable=False),
        sa.Column("window_end", sa.Text(), nullable=False),
        sa.Column("stats_revision", sa.Integer(), nullable=False),
        sa.Column("eligibility_revision", sa.Integer(), nullable=False),
        sa.Column("rules_json", sa.Text(), nullable=False),
        sa.Column("manifest_hash", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.PrimaryKeyConstraint("id", name="pk_statistics_sets"),
        sa.UniqueConstraint(
            "window_start",
            "window_end",
            "stats_revision",
            name="uq_statistics_sets_window_start_window_end_stats_revision",
        ),
        sa.CheckConstraint(
            "status IN ('BUILDING','PUBLISHED')", name="ck_statistics_sets_status_values"
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_statistics_sets_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "statistics_set_cases",
        sa.Column("statistics_set_id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("week_start", sa.Text(), nullable=False),
        sa.Column("contribution_set_id", sa.Text(), nullable=False),
        sa.Column("eligible", sa.Integer(), nullable=False),
        sa.Column("exclusion_reason", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint(
            "statistics_set_id", "case_id", "week_start", name="pk_statistics_set_cases"
        ),
        sa.ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_statistics_set_cases_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_statistics_set_cases_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["contribution_set_id"],
            ["contribution_sets.id"],
            name="fk_statistics_set_cases_contribution_set_id_contribution_sets",
            ondelete="RESTRICT",
        ),
    )
    op.create_table(
        "statistics_set_snapshots",
        sa.Column("statistics_set_id", sa.Text(), nullable=False),
        sa.Column("cluster_id", sa.Text(), nullable=False),
        sa.Column("week_start", sa.Text(), nullable=False),
        sa.Column("snapshot_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint(
            "statistics_set_id",
            "cluster_id",
            "week_start",
            name="pk_statistics_set_snapshots",
        ),
        sa.ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_statistics_set_snapshots_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_statistics_set_snapshots_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["snapshot_id"],
            ["term_frequency_snapshots.id"],
            name="fk_statistics_set_snapshots_snapshot_id_term_f_022725a602c9d7dc",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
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
    op.create_table(
        "raw_term_extractions",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("case_id", sa.Text(), nullable=False),
        sa.Column("input_item_id", sa.Text(), nullable=False),
        sa.Column("surface_form", sa.Text(), nullable=False),
        sa.Column("normalized_form", sa.Text(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("confidence", sa.REAL(), nullable=False),
        sa.Column("evidence_json", sa.Text(), nullable=False),
        sa.Column("model_call_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_raw_term_extractions"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_raw_term_extractions_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["case_id"],
            ["video_cases.id"],
            name="fk_raw_term_extractions_case_id_video_cases",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["input_item_id"],
            ["weekly_run_inputs.id"],
            name="fk_raw_term_extractions_input_item_id_weekly_run_inputs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["model_call_id"],
            ["model_calls.id"],
            name="fk_raw_term_extractions_model_call_id_model_calls",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["input_item_id", "run_id", "case_id"],
            ["weekly_run_inputs.id", "weekly_run_inputs.run_id", "weekly_run_inputs.case_id"],
            name="fk_raw_term_extractions_input_item_id_run_id_c_90331b93c6f68932",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_raw_term_extractions_run_id_normalized_form",
        "raw_term_extractions",
        ["run_id", "normalized_form"],
    )
    op.create_index("ix_raw_term_extractions_case_id", "raw_term_extractions", ["case_id"])
    op.create_table(
        "lexicon_candidates",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("run_id", sa.Text(), nullable=False),
        sa.Column("cluster_id", sa.Text(), nullable=False),
        sa.Column("proposed_name", sa.Text(), nullable=False),
        sa.Column("four_week_occurrences", sa.Integer(), nullable=False),
        sa.Column("four_week_documents", sa.Integer(), nullable=False),
        sa.Column("active_weeks", sa.Integer(), nullable=False),
        sa.Column("stability_score", sa.REAL(), nullable=False),
        sa.Column("statistics_set_id", sa.Text(), nullable=False),
        sa.Column("supersedes_candidate_id", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False, server_default=UTC_NOW),
        sa.PrimaryKeyConstraint("id", name="pk_lexicon_candidates"),
        sa.UniqueConstraint(
            "run_id",
            "cluster_id",
            "statistics_set_id",
            name="uq_lexicon_candidates_run_id_cluster_id_statistics_set_id",
        ),
        sa.UniqueConstraint(
            "id", "statistics_set_id", name="uq_lexicon_candidates_id_statistics_set_id"
        ),
        sa.CheckConstraint(
            "status IN ('PENDING','APPROVED','REJECTED','OBSERVING')",
            name="ck_lexicon_candidates_status_values",
        ),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["weekly_lexicon_runs.id"],
            name="fk_lexicon_candidates_run_id_weekly_lexicon_runs",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["cluster_id"],
            ["term_clusters.id"],
            name="fk_lexicon_candidates_cluster_id_term_clusters",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_lexicon_candidates_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["supersedes_candidate_id"],
            ["lexicon_candidates.id"],
            name="fk_lexicon_candidates_supersedes_candidate_id_c08e09e6c297cfcd",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_lexicon_candidates_status_created_at",
        "lexicon_candidates",
        ["status", "created_at"],
    )
    op.create_table(
        "lexicon_reviews",
        sa.Column("id", sa.Text(), nullable=False),
        sa.Column("candidate_id", sa.Text(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("reviewer", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("reviewed_at", sa.Text(), nullable=False),
        sa.Column("resulting_term_id", sa.Text(), nullable=True),
        sa.Column("statistics_set_id", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_lexicon_reviews"),
        sa.UniqueConstraint("candidate_id", name="uq_lexicon_reviews_candidate_id"),
        sa.CheckConstraint(
            "decision IN ('APPROVED','REJECTED')", name="ck_lexicon_reviews_decision_values"
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["lexicon_candidates.id"],
            name="fk_lexicon_reviews_candidate_id_lexicon_candidates",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["resulting_term_id"],
            ["psych_terms.id"],
            name="fk_lexicon_reviews_resulting_term_id_psych_terms",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["statistics_set_id"],
            ["statistics_sets.id"],
            name="fk_lexicon_reviews_statistics_set_id_statistics_sets",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id", "statistics_set_id"],
            ["lexicon_candidates.id", "lexicon_candidates.statistics_set_id"],
            name="fk_lexicon_reviews_candidate_id_statistics_set_3f3fe4598de05af3",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer"],
            ["users.id"],
            name="fk_lexicon_reviews_reviewer_users",
            ondelete="RESTRICT",
        ),
    )

    # 三表必须为空，所以batch只复制空结构；显式保留0001全部对象并新增一条FK。
    with op.batch_alter_table("case_term_labels", recreate="always") as batch_op:
        batch_op.create_foreign_key(
            "fk_case_term_labels_term_id_psych_terms",
            "psych_terms",
            ["term_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    with op.batch_alter_table("scoring_runs", recreate="always") as batch_op:
        batch_op.create_foreign_key(
            "fk_scoring_runs_statistics_set_id_statistics_sets",
            "statistics_sets",
            ["statistics_set_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    with op.batch_alter_table("scoring_items", recreate="always") as batch_op:
        batch_op.create_foreign_key(
            "fk_scoring_items_term_id_psych_terms",
            "psych_terms",
            ["term_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    _verify_foreign_keys(connection)


def downgrade() -> None:
    """移除三条跨卡FK及15表；仅承诺空库schema可逆。"""
    connection = _online_connection()
    with op.batch_alter_table("scoring_items", recreate="always") as batch_op:
        batch_op.drop_constraint("fk_scoring_items_term_id_psych_terms", type_="foreignkey")
    with op.batch_alter_table("scoring_runs", recreate="always") as batch_op:
        batch_op.drop_constraint(
            "fk_scoring_runs_statistics_set_id_statistics_sets", type_="foreignkey"
        )
    with op.batch_alter_table("case_term_labels", recreate="always") as batch_op:
        batch_op.drop_constraint("fk_case_term_labels_term_id_psych_terms", type_="foreignkey")

    op.drop_table("lexicon_reviews")
    op.drop_table("lexicon_candidates")
    op.drop_table("raw_term_extractions")
    op.drop_table("statistics_set_snapshots")
    op.drop_table("statistics_set_cases")
    op.drop_table("statistics_sets")
    op.drop_table("term_frequency_snapshots")
    op.drop_table("frequency_contributions")
    op.drop_table("contribution_sets")
    op.drop_table("weekly_run_inputs")
    op.drop_table("term_cluster_members")
    op.drop_table("psych_synonyms")
    op.drop_table("psych_terms")
    op.drop_table("term_clusters")
    op.drop_table("weekly_lexicon_runs")
    _verify_foreign_keys(connection)
