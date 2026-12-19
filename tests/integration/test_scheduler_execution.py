from __future__ import annotations


def test_keyword_collection_has_optional_candidate_and_progress_seams() -> None:
    """关键词批采集兼容固定候选与进度回调可选注入。"""
    from inspect import signature

    from app.agents.collection import collect_keyword_batch

    parameters = signature(collect_keyword_batch).parameters
    assert "candidate_bvids" in parameters and parameters["candidate_bvids"].default is None
    assert "progress_callback" in parameters and parameters["progress_callback"].default is None


def test_collection_supports_externally_leased_parent_job() -> None:
    """URL链可使用外部租约，不会另建任务或自领租约。"""
    from inspect import signature

    from app.agents.collection import collect_bilibili_link

    parameters = signature(collect_bilibili_link).parameters
    assert "lease_token" in parameters and parameters["lease_token"].default is None
