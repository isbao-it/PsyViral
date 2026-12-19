"""卡02a独立临时库数据图；输入均为显式合法行，不从ORM推导。"""

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

STAMP = "2026-09-13T00:00:00+00:00"
CASE_GRAPH = (
    "users",
    "job_runs",
    "video_cases",
    "case_revisions",
    "case_analyses",
    "video_tags",
    "video_comments",
    "transcript_segments",
    "content_categories",
    "case_categories",
)
SCRIPT_GRAPH = (
    "chat_sessions",
    "script_documents",
    "script_versions",
    "ai_proposals",
    "proposal_decisions",
    "chat_messages",
)
ROWS = {
    "users": dict(
        id="u1",
        normalized_email="test@example.invalid",
        password_hash="test-only-hash",
        role="USER",
        status="enabled",
        token_version=0,
        quota_enabled=0,
    ),
    "guest_devices": dict(
        id="g1",
        fingerprint_hmac="test-hmac",
        used_count=0,
        reserved_count=0,
        total_limit=5,
        policy_version="closed-test-v1",
    ),
    "job_runs": dict(
        id="j1",
        job_type="COLLECT",
        idempotency_key="daily-2026-09-12",
        status="RUNNING",
        scheduled_for=STAMP,
        attempt=1,
    ),
    "job_steps": dict(
        job_id="j1", step_name="COLLECT", status="RUNNING", checkpoint_json="{}", attempt=1
    ),
    "video_cases": dict(
        id="v1",
        platform="bilibili",
        external_id="external-1",
        canonical_url="https://example.invalid/video/1",
        title="测试视频",
        author="作者",
        description="简介",
        transcript="全文",
        transcript_source="subtitle",
        published_at=STAMP,
        collected_at=STAMP,
        views=1,
        likes=1,
        content_hash="hash",
        raw_metadata_json="{}",
    ),
    "case_revisions": dict(
        id="r1",
        case_id="v1",
        revision_no=1,
        before_json="{}",
        after_json="{}",
        reason="首次采集",
        actor_user_id="u1",
    ),
    "case_analyses": dict(
        id="a1",
        case_id="v1",
        summary="摘要",
        psychology_json="{}",
        evidence_json="{}",
        model_provider="fake",
        model_name="fake",
        prompt_version="v1",
        input_hash="hash",
        version_no=1,
        source_case_revision=1,
        status="completed",
        job_id="j1",
    ),
    "video_tags": dict(case_id="v1", tag="标签", normalized_tag="标签"),
    "video_comments": dict(
        id="c1",
        case_id="v1",
        external_comment_id="comment-1",
        author_hash="anon",
        content="评论",
        like_count=1,
        published_at=STAMP,
        collected_at=STAMP,
    ),
    "transcript_segments": dict(
        id="t1", case_id="v1", seq=1, start_ms=0, end_ms=1000, text="片段", source="subtitle"
    ),
    "content_categories": dict(id="cat1", name="测试分类", definition="定义", active=1),
    "case_categories": dict(
        case_id="v1", category_id="cat1", confidence=0.9, source="fake", analysis_id="a1"
    ),
    "chat_sessions": dict(
        id="s1",
        user_id="u1",
        title="会话",
        confirmed_direction_json="{}",
        summary="摘要",
        revision=1,
    ),
    "chat_messages": dict(id="m1", session_id="s1", role="USER", content="消息", sequence_no=1),
    "script_documents": dict(id="d1", session_id="s1", title="剧本"),
    "script_versions": dict(
        id="sv1",
        script_id="d1",
        version_no=1,
        origin="INITIAL",
        content="剧本正文",
        unified_diff="",
        content_hash="hash",
    ),
    "ai_proposals": dict(
        id="p1",
        script_id="d1",
        session_id="s1",
        based_on_version_id="sv1",
        content="提案",
        unified_diff="diff",
        status="PENDING",
    ),
    "proposal_decisions": dict(
        id="pd1", proposal_id="p1", decision="reject", expected_version_id="sv1"
    ),
    "usage_events": dict(
        id="e1",
        principal_type="USER",
        user_id="u1",
        request_id="req-1",
        status="RESERVED",
        counted_requests=0,
        reserved_tokens=0,
        input_tokens=0,
        output_tokens=0,
        estimated_cost=0.0,
        policy_version="closed-test-v1",
    ),
    "usage_daily": dict(
        principal_type="SYSTEM",
        principal_id="scheduler",
        business_date="2026-09-13",
        request_count=1,
        input_tokens=0,
        output_tokens=0,
        estimated_cost=0.0,
    ),
    "quality_metrics": dict(
        id="q1",
        metric_name="test",
        scope="test",
        value=1.0,
        sample_count=1,
        window_start=STAMP,
        window_end=STAMP,
        details_json="{}",
    ),
}


class DbRows:
    """为测试提供显式数据图写入和失败后行数检查，不实现业务仓储。"""

    def __init__(self, engine: Engine) -> None:
        """保存仅指向临时文件的引擎。"""
        self.engine = engine

    def row(self, table: str, **changes: Any) -> dict[str, Any]:
        """返回指定表的合法行副本，并应用测试要破坏的字段。"""
        return ROWS[table] | changes

    def insert(self, table: str, **changes: Any) -> None:
        """独立事务插入一行，异常由engine.begin自动回滚。"""
        values = self.row(table, **changes)
        with self.engine.begin() as connection:
            self.write(connection, table, values)

    def write(self, connection: Any, table: str, values: dict[str, Any]) -> None:
        """在传入测试事务内写显式字段，表名限定为测试白名单。"""
        assert table in ROWS
        columns = ", ".join(values)
        bindings = ", ".join(":" + c for c in values)
        connection.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({bindings})"), values)

    def count(self, table: str) -> int:
        """用独立连接返回临时表精确行数。"""
        assert table in ROWS or table == "case_term_labels"
        with self.engine.connect() as connection:
            return connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()

    def reject(self, table: str, check: str | None = None, **changes: Any) -> None:
        """验证非法写入被拒绝，且失败事务结束后行数不变。"""
        before = self.count(table)
        with pytest.raises(IntegrityError) as caught:
            self.insert(table, **changes)
        if check is not None:
            assert check in str(caught.value.orig)
        assert self.count(table) == before

    def unique(self, table: str, name: str, columns: list[str]) -> None:
        """从真库反射命名唯一键及物理列顺序。"""
        constraints = {
            c["name"]: c["column_names"] for c in inspect(self.engine).get_unique_constraints(table)
        }
        assert constraints[name] == columns

    def graph(self, tables: tuple[str, ...]) -> None:
        """在单事务写最小图，循环指针必须在父行齐备后更新。"""
        with self.engine.begin() as connection:
            for table in tables:
                self.write(connection, table, self.row(table))
            if tables == CASE_GRAPH:
                connection.execute(
                    text("UPDATE video_cases SET current_analysis_id='a1' WHERE id='v1'")
                )
            if tables == SCRIPT_GRAPH:
                connection.execute(
                    text("UPDATE script_documents SET current_version_id='sv1' WHERE id='d1'")
                )


@pytest.fixture
def db_rows(migrated_db: Engine) -> DbRows:
    """返回仅供当前集成测试的临时库构造器。"""
    return DbRows(migrated_db)


@pytest.fixture
def case_graph(db_rows: DbRows) -> DbRows:
    """写固定10表各1行的案例图，明确不写case_term_labels。"""
    db_rows.graph(CASE_GRAPH)
    return db_rows


@pytest.fixture
def script_graph(db_rows: DbRows) -> DbRows:
    """写用户和会话、剧本、版本、提案、决策、消息各1行。"""
    db_rows.insert("users")
    db_rows.graph(SCRIPT_GRAPH)
    return db_rows


@pytest.fixture
def invalid_enum(db_rows: DbRows) -> Callable[[str, str], None]:
    """返回先造合法父图再单独破坏枚举列的测试操作。"""
    db_rows.insert("users")
    db_rows.insert("guest_devices")
    db_rows.insert("job_runs")
    db_rows.graph(SCRIPT_GRAPH)

    def reject(table: str, column: str) -> None:
        changes: dict[str, Any] = {column: "INVALID"}
        if "id" in ROWS[table]:
            changes["id"] = "bad-" + table
        # 破坏枚举时保持其他唯一键合法，确保命中目标CHECK。
        changes.update(
            {
                "users": {"normalized_email": "other@example.invalid"},
                "chat_messages": {"sequence_no": 2},
                "script_versions": {"version_no": 2},
                "job_runs": {"idempotency_key": "other-job"},
            }.get(table, {})
        )
        db_rows.reject(table, f"ck_{table}_{column}_values", **changes)

    return reject
