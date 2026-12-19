from __future__ import annotations


def test_keyword_batch_accepts_frozen_candidates_without_search() -> None:
    """断点恢复可直接消费父任务冻结的候选BVID。"""
    from inspect import signature

    from app.agents.collection import collect_keyword_batch

    assert "candidate_bvids" in signature(collect_keyword_batch).parameters
