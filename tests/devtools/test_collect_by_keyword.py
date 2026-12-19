"""卡19关键词批量采集的参数、编排与真实 SQLite 账本测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import func, select

from app.core.config import Settings
from app.db.base import Base
from app.db.models import JobRun, JobStep, TranscriptSegment, VideoCase, VideoComment, VideoTag
from app.db.session import create_db_engine, create_session_factory
from app.domain.entities import DomainError, RecordedVideo, TranscriptPayload
from app.repositories.api import ApiReadRepository
from app.repositories.cases import CaseRepository
from app.repositories.jobs import JobRepository

IDS = ("BV13Mh76SEXf", "BV1xx411c7mD", "BV1AbCdE2345")
NOW = datetime(2026, 9, 26, 2, tzinfo=UTC)


class FixedClock:
    """为批量命令和仓储提供相同的 UTC 时间。"""

    def now(self) -> datetime:
        """返回固定 UTC 时间。"""
        return NOW


def _video(bvid: str) -> RecordedVideo:
    """按卡18真实领域构造方式提供完整 view 链结果。"""
    return RecordedVideo(
        platform="bilibili",
        external_id=bvid,
        canonical_url=f"https://www.bilibili.com/video/{bvid}",
        title="view纯标题",
        author="作者",
        description=None,
        tags=("完整标签",),
        transcript=TranscriptPayload(
            video_ref=bvid,
            text=None,
            source="NONE",
            segments=(),
            is_complete=False,
            quality_code="NO_SUBTITLE",
        ),
        published_at=None,
        collected_at=NOW,
        views=1,
        likes=1,
        content_hash="a" * 64,
        raw_metadata_json="{}",
        retention="PERMANENT",
    )


def _dependencies(tmp_path):
    """建立真 SQLite、真仓储和真领域 DTO，仅平台边界由 fake 替身提供。"""
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'card19.sqlite3').as_posix()}")
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    clock = FixedClock()
    crawler = Mock()
    crawler.fetch_video.side_effect = lambda ref: _video(ref.rsplit("/", 1)[-1])
    crawler.fetch_comments.return_value = ()
    return (
        engine,
        ApiReadRepository(factory),
        JobRepository(factory, clock),
        CaseRepository(factory, clock),
        crawler,
        clock,
    )


def _run(keywords, max_videos, api, jobs, cases, crawler, clock, **kwargs):
    """使用生产批量命令的依赖签名执行一次离线批次。"""
    from app.agents.collection import collect_keyword_batch

    return collect_keyword_batch(
        keywords=keywords,
        max_videos_per_keyword=max_videos,
        comment_limit=0,
        order="pubdate",
        daily_limit=100,
        batch_max_minutes=60,
        api=api,
        jobs=jobs,
        cases=cases,
        crawler=crawler,
        clock=clock,
        monotonic_clock=lambda: 0.0,
        **kwargs,
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("bilibili_daily_video_limit", 0),
        ("bilibili_daily_video_limit", 501),
        ("bilibili_daily_video_limit", True),
        ("bilibili_batch_max_minutes", 0),
        ("bilibili_batch_max_minutes", 121),
        ("bilibili_batch_max_minutes", True),
    ],
)
def test_bg01_config_rejects_bad_double_gates(field, value) -> None:
    """条数与时长配置严格限制于用户批准的范围。"""
    with pytest.raises(ValidationError, match="invalid_collection_config"):
        Settings(_env_file=None, **{field: value})


def test_bg01_cli_fails_before_http_or_database(tmp_path, monkeypatch, capsys) -> None:
    """关闭开关、坏密钥和错误参数都不触发迁移或适配器。"""
    from app.devtools import collect_by_keyword as cli

    calls: list[str] = []
    monkeypatch.setattr(cli, "_upgrade_database", lambda _: calls.append("db"))
    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda *_a, **_k: calls.append("http"))
    disabled = Settings(_env_file=None, data_path=str(tmp_path))
    assert cli.main(["--keyword", "心理学", "--max-videos", "3"], settings=disabled) == 2
    assert capsys.readouterr().err.strip() == "invalid_collection_config"
    enabled = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    for args, code in [
        (["--keyword", "  ", "--max-videos", "3"], "invalid_keyword"),
        (["--keyword", "心理学", "--max-videos", "0"], "invalid_limit"),
        (["--keyword", "心理学", "--max-videos", "501"], "invalid_limit"),
        (["--keyword", "心理学", "--max-videos", "3", "--comment-limit", "101"], "invalid_limit"),
    ]:
        assert cli.main(args, settings=enabled) == 2
        assert capsys.readouterr().err.strip() == code
    assert calls == []


def test_bg03_first_seen_dedup_after_each_keyword_limit(tmp_path) -> None:
    """规范化同词只搜一次，跨词重复进入跳过账本并合并命中词。"""
    engine, api, jobs, cases, crawler, clock = _dependencies(tmp_path)
    crawler.search_by_keyword.side_effect = [IDS[:2], IDS[1:3]]
    try:
        report = _run(["  心理学  ", "心理学", "塔罗"], 2, api, jobs, cases, crawler, clock)
        assert report["keywords"] == ["心理学", "塔罗"]
        assert report["candidate_count"] == 4
        assert report["unique_candidate_count"] == 3
        assert (report["success_count"], report["skipped_count"], report["failed_count"]) == (
            3,
            1,
            0,
        )
        assert [item["external_id"] for item in report["items"]] == [*IDS[:2], IDS[1], IDS[2]]
        assert report["items"][1]["matched_keywords"] == ["心理学", "塔罗"]
        assert crawler.search_by_keyword.call_count == 2
        assert [call.args[0] for call in crawler.fetch_video.call_args_list] == [
            f"https://www.bilibili.com/video/{bvid}" for bvid in IDS
        ]
    finally:
        engine.dispose()


def test_bg04_bg06_real_four_tables_jobs_and_rerun(tmp_path) -> None:
    """真仓储首次只按 view DTO 入四表并逐视频建 job，复跑零新增。"""
    engine, api, jobs, cases, crawler, clock = _dependencies(tmp_path)
    crawler.search_by_keyword.return_value = IDS
    models = (VideoCase, VideoTag, VideoComment, TranscriptSegment, JobRun, JobStep)
    try:
        first = _run(["心理学"], 3, api, jobs, cases, crawler, clock)
        with engine.connect() as connection:
            counts = tuple(
                connection.scalar(select(func.count()).select_from(model)) for model in models
            )
        assert counts == (3, 3, 0, 0, 3, 6)
        assert first["batch_status"] == "SUCCESS" and first["stopped_reason"] == "completed"
        assert first["success_count"] == 3
        assert all(
            set(item)
            == {"external_id", "status", "job_id", "case_id", "error_code", "matched_keywords"}
            for item in first["items"]
        )
        assert "view纯标题" not in str(first)
        assert first["items"][0]["job_id"] is not None
        second = _run(["心理学"], 3, api, jobs, cases, crawler, clock)
        with engine.connect() as connection:
            replay_counts = tuple(
                connection.scalar(select(func.count()).select_from(model)) for model in models
            )
        assert second["success_count"] == 0 and second["skipped_count"] == 3
        assert all(item["status"] == "SKIPPED_DUPLICATE" for item in second["items"])
        assert replay_counts == counts
        assert crawler.fetch_video.call_count == 3
    finally:
        engine.dispose()


def test_bg05_quota_truncates_without_rolling_back_success(tmp_path) -> None:
    """每日配额耗尽后未运行候选不产生 HTTP 或 job。"""
    from app.agents.collection import collect_keyword_batch

    engine, api, jobs, cases, crawler, clock = _dependencies(tmp_path)
    crawler.search_by_keyword.side_effect = [(IDS[0],), (IDS[1],)]
    try:
        report = collect_keyword_batch(
            keywords=["心理学", "塔罗"],
            max_videos_per_keyword=1,
            comment_limit=0,
            order="pubdate",
            daily_limit=1,
            batch_max_minutes=60,
            api=api,
            jobs=jobs,
            cases=cases,
            crawler=crawler,
            clock=clock,
            monotonic_clock=lambda: 0.0,
        )
        assert report["stopped_reason"] == "quota_exhausted"
        assert [item["status"] for item in report["items"]] == ["SUCCESS", "NOT_RUN_QUOTA"]
        assert crawler.fetch_video.call_count == 1
        assert (
            cases.count_daily_collections(
                "bilibili", NOW.replace(hour=0), NOW.replace(hour=0, day=27)
            )
            == 1
        )
    finally:
        engine.dispose()


def test_bg07_action_required_stops_without_next_request(tmp_path) -> None:
    """平台拦截立即停批，普通形状错误仅记单项失败。"""
    engine, api, jobs, cases, crawler, clock = _dependencies(tmp_path)
    crawler.search_by_keyword.return_value = IDS
    crawler.fetch_video.side_effect = [
        DomainError("invalid_external_content"),
        DomainError("bilibili_action_required"),
    ]
    try:
        report = _run(["心理学"], 3, api, jobs, cases, crawler, clock)
        assert [item["error_code"] for item in report["items"][:2]] == [
            "invalid_external_content",
            "bilibili_action_required",
        ]
        assert report["stopped_reason"] == "action_required"
        assert crawler.fetch_video.call_count == 2
    finally:
        engine.dispose()


def test_bg05_time_limit_stops_before_next_view(tmp_path) -> None:
    """搜索后时间闸已到时保留报告，但不开始视频取数或任务。"""
    from app.agents.collection import collect_keyword_batch

    engine, api, jobs, cases, crawler, clock = _dependencies(tmp_path)
    crawler.search_by_keyword.return_value = IDS[:1]
    ticks = iter((0.0, 0.0, 3601.0))
    try:
        report = collect_keyword_batch(
            keywords=["心理学"],
            max_videos_per_keyword=1,
            comment_limit=0,
            order="pubdate",
            daily_limit=100,
            batch_max_minutes=60,
            api=api,
            jobs=jobs,
            cases=cases,
            crawler=crawler,
            clock=clock,
            monotonic_clock=lambda: next(ticks),
        )
        assert report["stopped_reason"] == "time_limit_reached"
        crawler.fetch_video.assert_not_called()
        with engine.connect() as connection:
            assert connection.scalar(select(func.count()).select_from(JobRun)) == 0
    finally:
        engine.dispose()


def test_bg08_probe_cli_outputs_only_statistics(tmp_path, monkeypatch, capsys) -> None:
    """探针双采样只打印脱敏统计，不调用采集或建库。"""
    from app.devtools import collect_by_keyword as cli

    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    orders: list[str | None] = []

    class ProbeAdapter:
        """仅模拟只读的适配器公开探针接口。"""

        def __init__(self, *_args, **_kwargs) -> None:
            """记录 CLI 构造，不建立真实连接。"""

        def probe_search_videos(self, keyword: str, pages: int, order: str | None = None) -> dict:
            """返回无外部正文的探针统计。"""
            orders.append(order)
            return {"candidate_ceiling": 1000, "sample_size": 20, "top5": [], "verdict": "有料"}

    monkeypatch.setattr(cli, "BilibiliHttpAdapter", ProbeAdapter)
    monkeypatch.setattr(cli, "_upgrade_database", lambda _: pytest.fail("探针不得建库"))
    assert cli.main(["--keyword", "心理学", "--probe"], settings=settings) == 0
    assert orders == [None, "click"]
    output = json.loads(capsys.readouterr().out)
    assert output["keyword"] == "心理学" and output["general"]["candidate_ceiling"] == 1000
    assert not (tmp_path / "cases.sqlite3").exists()


def test_bg08_cli_real_assembly_with_mock_transport_and_sqlite(
    tmp_path, monkeypatch, capsys
) -> None:
    """CLI 走真装配、真领域和真 SQLite；仅平台传输及 DNS 对端由 fake 提供。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter
    from app.devtools import collect_by_keyword as cli

    active = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    sample_path = (
        Path(__file__).resolve().parents[2]
        / "tests/fixtures/bilibili/card19_search_page1_sample.json"
    )
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    observed = sample["data"]["result"][0]
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        paths.append(path)
        if path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": -101,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if path.endswith("/search/type"):
            return httpx.Response(200, json=sample)
        if path.endswith("/view"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": observed["bvid"],
                        "title": "view纯标题",
                        "owner": {"name": "作者"},
                        "desc": "简介",
                        "pubdate": 1790060360,
                        "stat": {"view": 10212, "like": 2},
                        "cid": 7,
                    },
                },
            )
        if path.endswith("/tags"):
            return httpx.Response(200, json={"code": 0, "data": [{"tag_name": "完整标签"}]})
        if path.endswith("/v2"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "subtitle": {"subtitles": []},
                    },
                },
            )
        return httpx.Response(200)

    adapter = BilibiliHttpAdapter(
        active,
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda _host: ("8.8.8.8",),
        peer_resolver=lambda _response: "8.8.8.8",
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda *_a, **_k: adapter)
    args = ["--keyword", "猫头鹰", "--max-videos", "1", "--comment-limit", "0"]
    assert cli.main(args, settings=active) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["success_count"] == 1 and first["items"][0]["job_id"]
    assert first["items"][0]["external_id"] == observed["bvid"]
    assert cli.main(args, settings=active) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["success_count"] == 0 and second["skipped_count"] == 1
    assert second["items"][0]["status"] == "SKIPPED_DUPLICATE"
    assert paths.count("/x/web-interface/view") == 1
    engine = create_db_engine(f"sqlite:///{(tmp_path / 'cases.sqlite3').as_posix()}")
    try:
        with engine.connect() as connection:
            assert tuple(
                connection.scalar(select(func.count()).select_from(model))
                for model in (
                    VideoCase,
                    VideoTag,
                    VideoComment,
                    TranscriptSegment,
                    JobRun,
                    JobStep,
                )
            ) == (1, 1, 0, 0, 1, 2)
            case = connection.execute(select(VideoCase.title)).scalar_one()
            assert case == "view纯标题"
            assert connection.execute(select(VideoTag.tag)).scalar_one() == "完整标签"
            assert observed["tag"] != "完整标签"
    finally:
        engine.dispose()
