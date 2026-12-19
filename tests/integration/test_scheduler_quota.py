from __future__ import annotations


def test_daily_admission_accepts_snapshot_fields() -> None:
    """每日任务受理仓储能保存快照载荷而非仅保存哈希。"""
    from inspect import signature

    from app.repositories.api import ApiReadRepository

    parameters = signature(ApiReadRepository.accept_job).parameters
    assert "payload" in parameters
