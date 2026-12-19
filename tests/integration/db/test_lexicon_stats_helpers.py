"""卡02b临时数据构造器；只为约束测试写显式行。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError

STAMP = "2026-09-07T00:00:00+00:00"
WEEK_1 = "2026-09-07T00:00:00+00:00"
WEEK_2 = "2026-08-31T00:00:00+00:00"
WINDOW_START = "2026-08-17T00:00:00+00:00"
WINDOW_END = "2026-09-14T00:00:00+00:00"


def uid(number: int) -> str:
    """把小整数转换成确定性UUID文本，便于断言关系图。"""
    return str(UUID(int=number))


U1, U2 = uid(1), uid(2)
JOB1 = uid(10)
V1, V2, V3 = uid(20), uid(21), uid(22)
R1, R2, R3 = uid(30), uid(31), uid(32)
A1, A2, A3 = uid(40), uid(41), uid(42)
CAT1, SESSION1 = uid(50), uid(51)
EVENT1, CALL1 = uid(60), uid(61)
RUN1, RUN2 = uid(70), uid(71)
CLUSTER1, CLUSTER2 = uid(80), uid(81)
TERM1, TERM2 = uid(90), uid(91)
INPUT1, INPUT2, INPUT3 = uid(100), uid(101), uid(102)
CONTRIB1, CONTRIB2, CONTRIB3 = uid(110), uid(111), uid(112)
SNAP1, SNAP2 = uid(120), uid(121)
STATS1, STATS2 = uid(130), uid(131)
CANDIDATE1, CANDIDATE2 = uid(140), uid(141)


class LexiconRows:
    """向卡02b临时库写确定性关系图并核对失败回滚。"""

    def __init__(self, engine: Engine) -> None:
        """保存只指向pytest临时文件库的引擎。"""
        self.engine = engine

    def write(self, connection: Any, table: str, values: dict[str, Any]) -> None:
        """写一行显式字段；表名只来自当前测试源码。"""
        columns = ", ".join(values)
        bindings = ", ".join(f":{column}" for column in values)
        connection.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({bindings})"), values)

    def insert(self, table: str, values: dict[str, Any]) -> None:
        """在独立事务中插入一行，异常由事务上下文回滚。"""
        with self.engine.begin() as connection:
            self.write(connection, table, values)

    def insert_many(self, rows: Iterable[tuple[str, dict[str, Any]]]) -> None:
        """在一个事务中按依赖顺序写多张表。"""
        with self.engine.begin() as connection:
            for table, values in rows:
                self.write(connection, table, values)

    def count(self, table: str) -> int:
        """用独立连接读取表的精确行数。"""
        with self.engine.connect() as connection:
            return connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()

    def rows(self, table: str, columns: str = "*") -> list[tuple[Any, ...]]:
        """按rowid稳定读取测试表中的有序元组。"""
        with self.engine.connect() as connection:
            return [
                tuple(row)
                for row in connection.execute(text(f"SELECT {columns} FROM {table} ORDER BY rowid"))
            ]

    def reject(self, table: str, values: dict[str, Any], match: str | None = None) -> None:
        """断言写入失败且目标表行数保持不变。"""
        before = self.count(table)
        with pytest.raises(IntegrityError) as caught:
            self.insert(table, values)
        if match is not None:
            assert match in str(caught.value.orig)
        assert self.count(table) == before

    def seed_base(self) -> None:
        """写用户、三案例、分析、会话和模型调用的合法父图。"""
        rows: list[tuple[str, dict[str, Any]]] = []
        for number, user in enumerate((U1, U2), start=1):
            rows.append(
                (
                    "users",
                    {
                        "id": user,
                        "normalized_email": f"u{number}@example.invalid",
                        "password_hash": "test",
                        "role": "ADMIN",
                        "status": "enabled",
                        "token_version": 0,
                        "quota_enabled": 0,
                    },
                )
            )
        rows.append(
            (
                "job_runs",
                {
                    "id": JOB1,
                    "job_type": "ANALYZE",
                    "idempotency_key": "card02b",
                    "status": "SUCCESS",
                    "scheduled_for": STAMP,
                    "attempt": 1,
                },
            )
        )
        for index, (case, revision, analysis) in enumerate(
            ((V1, R1, A1), (V2, R2, A2), (V3, R3, A3)), start=1
        ):
            rows.append(
                (
                    "video_cases",
                    {
                        "id": case,
                        "platform": "bilibili",
                        "external_id": f"v{index}",
                        "canonical_url": f"https://example.invalid/{index}",
                        "title": f"案例{index}",
                        "author": "作者",
                        "description": "简介",
                        "transcript": "正文",
                        "transcript_source": "subtitle",
                        "published_at": STAMP,
                        "collected_at": STAMP,
                        "views": index,
                        "likes": index,
                        "content_hash": f"hash-{index}",
                        "raw_metadata_json": "{}",
                    },
                )
            )
            rows.append(
                (
                    "case_revisions",
                    {
                        "id": revision,
                        "case_id": case,
                        "revision_no": 1,
                        "before_json": "{}",
                        "after_json": "{}",
                        "reason": "初始",
                        "actor_user_id": U1,
                    },
                )
            )
            rows.append(
                (
                    "case_analyses",
                    {
                        "id": analysis,
                        "case_id": case,
                        "summary": "摘要",
                        "psychology_json": "{}",
                        "evidence_json": "{}",
                        "model_provider": "fake",
                        "model_name": "fake",
                        "prompt_version": "v1",
                        "input_hash": f"analysis-{index}",
                        "version_no": 1,
                        "source_case_revision": 1,
                        "status": "SUCCESS",
                        "job_id": JOB1,
                    },
                )
            )
        rows.extend(
            [
                (
                    "content_categories",
                    {"id": CAT1, "name": "分类", "definition": "定义", "active": 1},
                ),
                ("chat_sessions", {"id": SESSION1, "user_id": U1, "title": "会话", "revision": 1}),
                (
                    "usage_events",
                    {
                        "id": EVENT1,
                        "principal_type": "SYSTEM",
                        "request_id": "card02b-model",
                        "status": "SETTLED",
                        "counted_requests": 1,
                        "reserved_tokens": 0,
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "estimated_cost": 0.0,
                        "policy_version": "test",
                    },
                ),
                (
                    "model_calls",
                    {
                        "id": CALL1,
                        "task_type": "EXTRACT",
                        "provider": "fake",
                        "model": "fake",
                        "prompt_version": "v1",
                        "input_hash": "model-input",
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "cost_estimate": 0.0,
                        "latency_ms": 1,
                        "status": "SUCCESS",
                        "usage_event_id": EVENT1,
                        "attempt_no": 1,
                    },
                ),
            ]
        )
        self.insert_many(rows)

    def seed_lexicon(self, include_review: bool = False) -> None:
        """写15表均可引用的完整词库统计父图。"""
        self.insert_many(
            [
                ("weekly_lexicon_runs", weekly_run()),
                ("weekly_lexicon_runs", weekly_run(id=RUN2, pipeline_version="v2")),
                ("term_clusters", cluster()),
                (
                    "term_clusters",
                    cluster(id=CLUSTER2, representative_name="稀缺", normalized_key="稀缺"),
                ),
                ("psych_terms", term()),
                (
                    "psych_terms",
                    term(
                        id=TERM2, canonical_name="稀缺", normalized_name="稀缺", cluster_id=CLUSTER2
                    ),
                ),
                (
                    "psych_synonyms",
                    {"id": uid(150), "term_id": TERM1, "alias": "好奇", "normalized_alias": "好奇"},
                ),
                ("term_cluster_members", cluster_member()),
                ("weekly_run_inputs", weekly_input()),
                (
                    "weekly_run_inputs",
                    weekly_input(
                        id=INPUT2,
                        case_id=V2,
                        case_revision_id=R2,
                        analysis_id=A2,
                        input_hash="input-2",
                    ),
                ),
                ("contribution_sets", contribution_set()),
                (
                    "contribution_sets",
                    contribution_set(id=CONTRIB2, revision_no=2, supersedes_set_id=CONTRIB1),
                ),
                ("frequency_contributions", contribution()),
                ("term_frequency_snapshots", snapshot()),
                (
                    "term_frequency_snapshots",
                    snapshot(id=SNAP2, cluster_id=CLUSTER2, representative_name="稀缺"),
                ),
                ("statistics_sets", statistics_set()),
                (
                    "statistics_sets",
                    statistics_set(
                        id=STATS2, run_id=RUN2, stats_revision=2, manifest_hash="manifest-2"
                    ),
                ),
                ("statistics_set_cases", statistics_case()),
                ("statistics_set_snapshots", statistics_snapshot()),
                ("raw_term_extractions", extraction()),
                ("lexicon_candidates", candidate()),
                (
                    "lexicon_candidates",
                    candidate(
                        id=CANDIDATE2,
                        run_id=RUN2,
                        statistics_set_id=STATS2,
                        supersedes_candidate_id=CANDIDATE1,
                    ),
                ),
            ]
        )
        with self.engine.begin() as connection:
            connection.execute(
                text("UPDATE term_clusters SET linked_term_id=:term WHERE id=:cluster"),
                {"term": TERM1, "cluster": CLUSTER1},
            )
        if include_review:
            self.insert("lexicon_reviews", review())


def weekly_run(**changes: Any) -> dict[str, Any]:
    """返回周任务合法行。"""
    return {
        "id": RUN1,
        "week_start": WEEK_1,
        "week_end": WINDOW_END,
        "pipeline_version": "v1",
        "status": "SUCCESS",
        "source_case_count": 2,
        "input_manifest_hash": "manifest",
        "input_locked_at": STAMP,
        "started_at": STAMP,
        "finished_at": STAMP,
        **changes,
    }


def cluster(**changes: Any) -> dict[str, Any]:
    """返回词簇合法行。"""
    return {
        "id": CLUSTER1,
        "representative_name": "好奇",
        "normalized_key": "好奇",
        "linked_term_id": None,
        **changes,
    }


def term(**changes: Any) -> dict[str, Any]:
    """返回已批准正式词合法行。"""
    return {
        "id": TERM1,
        "canonical_name": "好奇",
        "normalized_name": "好奇",
        "definition": "信息缺口",
        "status": "ACTIVE",
        "source": "SEED",
        "cluster_id": CLUSTER1,
        "approved_at": STAMP,
        "approved_by": U1,
        **changes,
    }


def cluster_member(**changes: Any) -> dict[str, Any]:
    """返回词簇成员合法行。"""
    return {
        "cluster_id": CLUSTER1,
        "surface_form": "好奇心",
        "normalized_form": "好奇心",
        "merge_method": "exact",
        "merge_confidence": 1.0,
        "evidence_json": "{}",
        **changes,
    }


def weekly_input(**changes: Any) -> dict[str, Any]:
    """返回冻结输入合法行。"""
    payload = (
        '{"title":"案例","tags":["标签"],"transcript":"正文",'
        '"comments":["评论"],"categories":["分类"],"evidence":{"segment":1}}'
    )
    return {
        "id": INPUT1,
        "run_id": RUN1,
        "case_id": V1,
        "case_revision_id": R1,
        "analysis_id": A1,
        "input_json": payload,
        "input_hash": "input-1",
        "status": "SUCCESS",
        "error": None,
        **changes,
    }


def contribution_set(**changes: Any) -> dict[str, Any]:
    """返回完整贡献版本合法行。"""
    return {
        "id": CONTRIB1,
        "case_id": V1,
        "week_start": WEEK_1,
        "revision_no": 1,
        "input_item_id": INPUT1,
        "source_analysis_id": A1,
        "normalization_json": "{}",
        "supersedes_set_id": None,
        "status": "READY",
        **changes,
    }


def contribution(**changes: Any) -> dict[str, Any]:
    """返回频次贡献合法行。"""
    return {
        "id": uid(160),
        "contribution_set_id": CONTRIB1,
        "case_id": V1,
        "cluster_id": CLUSTER1,
        "week_start": WEEK_1,
        "occurrence_count": 2,
        "document_present": 1,
        "source_analysis_id": A1,
        **changes,
    }


def snapshot(**changes: Any) -> dict[str, Any]:
    """返回周快照合法行。"""
    return {
        "id": SNAP1,
        "cluster_id": CLUSTER1,
        "week_start": WEEK_1,
        "occurrence_count": 2,
        "document_count": 1,
        "representative_name": "好奇",
        "computed_at": STAMP,
        "stats_revision": 1,
        "eligibility_revision": 1,
        **changes,
    }


def statistics_set(**changes: Any) -> dict[str, Any]:
    """返回已发布统计集合合法行。"""
    return {
        "id": STATS1,
        "run_id": RUN1,
        "window_start": WINDOW_START,
        "window_end": WINDOW_END,
        "stats_revision": 1,
        "eligibility_revision": 1,
        "rules_json": "{}",
        "manifest_hash": "statistics-manifest",
        "status": "PUBLISHED",
        **changes,
    }


def statistics_case(**changes: Any) -> dict[str, Any]:
    """返回统计集合案例成员合法行。"""
    return {
        "statistics_set_id": STATS1,
        "case_id": V1,
        "week_start": WEEK_1,
        "contribution_set_id": CONTRIB1,
        "eligible": 1,
        "exclusion_reason": None,
        **changes,
    }


def statistics_snapshot(**changes: Any) -> dict[str, Any]:
    """返回统计集合快照链接合法行。"""
    return {
        "statistics_set_id": STATS1,
        "cluster_id": CLUSTER1,
        "week_start": WEEK_1,
        "snapshot_id": SNAP1,
        **changes,
    }


def extraction(**changes: Any) -> dict[str, Any]:
    """返回绑定冻结输入的原始提取合法行。"""
    return {
        "id": uid(170),
        "run_id": RUN1,
        "case_id": V1,
        "input_item_id": INPUT1,
        "surface_form": "好奇心",
        "normalized_form": "好奇心",
        "count": 2,
        "confidence": 0.9,
        "evidence_json": "{}",
        "model_call_id": CALL1,
        **changes,
    }


def candidate(**changes: Any) -> dict[str, Any]:
    """返回候选词合法行。"""
    return {
        "id": CANDIDATE1,
        "run_id": RUN1,
        "cluster_id": CLUSTER1,
        "proposed_name": "好奇",
        "four_week_occurrences": 2,
        "four_week_documents": 1,
        "active_weeks": 1,
        "stability_score": 0.5,
        "statistics_set_id": STATS1,
        "supersedes_candidate_id": None,
        "status": "PENDING",
        **changes,
    }


def review(**changes: Any) -> dict[str, Any]:
    """返回一次最终审核合法行。"""
    return {
        "id": uid(180),
        "candidate_id": CANDIDATE1,
        "decision": "REJECTED",
        "reviewer": U1,
        "reason": "证据不足",
        "reviewed_at": STAMP,
        "resulting_term_id": None,
        "statistics_set_id": STATS1,
        **changes,
    }


@pytest.fixture
def lexicon_rows(lexicon_stats_db: Engine) -> LexiconRows:
    """返回绑定卡02b临时库的数据构造器。"""
    return LexiconRows(lexicon_stats_db)
