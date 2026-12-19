"""最小证据图、软删除不变量与真SQLite外键拒绝。"""

from typing import Any

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

CASE_TABLES = (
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


def _one_each(rows: Any) -> None:
    assert {t: rows.count(t) for t in CASE_TABLES} == dict.fromkeys(CASE_TABLES, 1)


def test_case_graph_persists_exactly_one_row_per_table(case_graph: Any) -> None:
    """固定10表各1行且有效分析指针回填，不写词标签。"""
    _one_each(case_graph)
    assert case_graph.count("case_term_labels") == 0
    with case_graph.engine.connect() as connection:
        assert tuple(
            connection.execute(
                text("SELECT retention, visible, revision, current_analysis_id FROM video_cases")
            ).one()
        ) == ("PERMANENT", 1, 1, "a1")
        assert connection.execute(text("SELECT revision_no FROM case_revisions")).scalar_one() == 1


def test_deleted_case_cannot_remain_visible(case_graph: Any) -> None:
    """非空删除时间配visible=1由命名CHECK拒绝。"""
    case_graph.reject(
        "video_cases",
        "ck_video_cases_deleted_hidden",
        id="bad",
        external_id="bad",
        canonical_url="https://example.invalid/bad",
        deleted_at="2026-09-13T00:00:00Z",
        visible=1,
    )
    _one_each(case_graph)


def test_referenced_case_cannot_be_physically_deleted(case_graph: Any, db_contract: dict) -> None:
    """证据引用阻止硬删除，失败事务后整图仍完整。"""
    fk = next(
        c
        for c in inspect(case_graph.engine).get_foreign_keys("case_analyses")
        if c["constrained_columns"] == ["case_id"]
    )
    assert [
        fk["constrained_columns"],
        fk["referred_table"],
        fk["referred_columns"],
        fk["options"]["ondelete"],
    ] == db_contract["tables"]["case_analyses"]["FOREIGN KEY"][fk["name"]]
    with pytest.raises(IntegrityError):
        with case_graph.engine.begin() as connection:
            connection.execute(text("DELETE FROM video_cases WHERE id='v1'"))
    _one_each(case_graph)


def test_invalid_case_foreign_key_is_rejected(case_graph: Any) -> None:
    """引用不存在案例的评论写入失败，原图计数不变。"""
    fk = next(
        c
        for c in inspect(case_graph.engine).get_foreign_keys("video_comments")
        if c["constrained_columns"] == ["case_id"]
    )
    assert fk["name"] == "fk_video_comments_case_id_video_cases"
    assert fk["referred_table"] == "video_cases" and fk["referred_columns"] == ["id"]
    assert fk["options"]["ondelete"] == "RESTRICT"
    case_graph.reject(
        "video_comments", id="bad", case_id="nonexistent", external_comment_id="other"
    )
    _one_each(case_graph)


def test_case_revision_number_is_unique_per_case(case_graph: Any) -> None:
    """重复案例修订号触发已批准唯一键，原修订仍1行。"""
    case_graph.unique(
        "case_revisions", "uq_case_revisions_case_id_revision_no", ["case_id", "revision_no"]
    )
    case_graph.reject("case_revisions", id="r2")
    assert case_graph.count("case_revisions") == 1
