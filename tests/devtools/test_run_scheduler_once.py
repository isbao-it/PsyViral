from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.devtools.run_scheduler_once import build_parser, main


def _scheduler_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """提供逐调用前进的确定性 UTC 钟，消除机器耗时和同刻受理的排序歧义。"""
    from datetime import UTC, datetime, timedelta

    from app.devtools import collect_by_keyword

    current = datetime(2026, 10, 14, 1, tzinfo=UTC)

    def tick() -> datetime:
        """每次前进一微秒，模拟串行任务受理先后，仍保留原租约上界断言。"""
        nonlocal current
        current += timedelta(microseconds=1)
        return current

    clock = SimpleNamespace(now=tick)
    monkeypatch.setattr(collect_by_keyword, "_SystemClock", lambda: clock)
    return clock


def test_run_once_requires_one_explicit_mode() -> None:
    parser = build_parser()
    assert parser.parse_args(["--enqueue-today"]).enqueue_today is True
    assert parser.parse_args(["--job-id", "job-1"]).job_id == "job-1"
    with pytest.raises(SystemExit):
        parser.parse_args([])
    with pytest.raises(SystemExit):
        parser.parse_args(["--enqueue-today", "--job-id", "job-1"])


def test_disabled_switch_does_not_create_database_or_http(tmp_path, monkeypatch) -> None:
    """双闸关闭时在装配前返回稳定错误，数据库和 HTTP 构造器均不调用。"""
    from app.adapters import bilibili_http
    from app.devtools import collect_by_keyword

    def forbidden(*args, **kwargs):
        raise AssertionError("disabled scheduler touched infrastructure")

    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", forbidden)
    monkeypatch.setattr(collect_by_keyword, "_upgrade_database", forbidden)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_daily_enabled=False,
        bilibili_http_enabled=False,
    )
    assert main(["--enqueue-today"], settings=settings) == 2
    assert not list(tmp_path.iterdir())


def test_sweep_disabled_switch_is_successful_without_database_or_http(
    tmp_path, monkeypatch, capsys
) -> None:
    """双闸关闭时单独 sweep 安全跳过，不创建数据库也不构造 HTTP。"""
    from app.adapters import bilibili_http

    def forbidden(*args, **kwargs):
        raise AssertionError("disabled sweep touched HTTP")

    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", forbidden)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_daily_enabled=False,
        bilibili_http_enabled=False,
    )
    assert main(["--sweep"], settings=settings) == 0
    assert capsys.readouterr().out.strip() == (
        '{"swept":0,"succeeded":0,"failed":0,"skipped":0,"sweep_limit":20}'
    )
    assert not list(tmp_path.iterdir())


def test_sweep_with_no_due_jobs_is_empty_success_without_http(
    tmp_path, monkeypatch, capsys
) -> None:
    """真实空 SQLite 扫描无到期行时成功返回零，且不构造 crawler。"""
    from pydantic import SecretStr

    from app.adapters import bilibili_http

    def forbidden(*args, **kwargs):
        raise AssertionError("empty sweep touched HTTP")

    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", forbidden)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_daily_enabled=True,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    assert main(["--sweep"], settings=settings) == 0
    assert capsys.readouterr().out.strip() == (
        '{"swept":0,"succeeded":0,"failed":0,"skipped":0,"sweep_limit":20}'
    )


def test_sweep_setup_failure_is_reported_as_summary(tmp_path, monkeypatch, capsys) -> None:
    """sweep 初始化的领域失败转为汇总计数，不阻断 CLI 清理路径。"""
    from pydantic import SecretStr

    from app.devtools import run_scheduler_once
    from app.domain.entities import DomainError

    def fail_sweep(_settings):
        raise DomainError("invalid_collection_config")

    monkeypatch.setattr(run_scheduler_once, "_sweep_due_jobs", fail_sweep)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_daily_enabled=True,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    assert main(["--sweep"], settings=settings) == 2
    assert capsys.readouterr().out.strip() == (
        '{"swept":0,"succeeded":0,"failed":1,"skipped":0,"sweep_limit":20}'
    )
    assert not list(tmp_path.iterdir())


def test_sweep_isolates_bad_and_retryable_jobs_and_still_enqueues_today(
    tmp_path, monkeypatch, capsys
) -> None:
    """真实 SQLite 验证坏任务终结、其它任务推进及每日任务不被 sweep 阻断。"""
    import json
    import sqlite3
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    from pydantic import SecretStr

    from app.adapters import bilibili_http
    from app.devtools import run_scheduler_once

    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = ((), False)
    crawler.list_weekly_issues.return_value = []
    crawler.search_by_keyword.return_value = []
    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", lambda *a, **kw: crawler)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
        scheduler_lease_seconds="120",
        scheduler_max_attempts="3",
    )
    assert main(["--enqueue-today", "--source", "popular"], settings=settings) == 0
    first = json.loads(capsys.readouterr().out)["job_id"]
    assert main(["--enqueue-today", "--source", "weekly"], settings=settings) == 0
    second = json.loads(capsys.readouterr().out)["job_id"]
    assert (
        main(["--enqueue-today", "--source", "keyword", "--keyword", "心理学"], settings=settings)
        == 0
    )
    retry_id = json.loads(capsys.readouterr().out)["job_id"]
    db_path = tmp_path / "cases.sqlite3"
    expired = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
    with sqlite3.connect(db_path) as db:
        db.execute(
            "UPDATE job_runs SET status='RUNNING', lease_until=? WHERE id IN (?, ?)",
            (expired, first, second),
        )
        db.execute(
            "UPDATE job_runs SET job_type='COLLECTION', idempotency_key=? WHERE id=?",
            ("COLLECTION:invalid", first),
        )
        db.execute(
            "UPDATE job_runs SET status='RUNNING', lease_until=? WHERE id=?", (expired, retry_id)
        )
    original_run_once = run_scheduler_once.run_once

    def fail_retry(settings_arg, *, job_id=None, **kwargs):
        if job_id == retry_id:
            raise RuntimeError("transient fixture")
        return original_run_once(settings_arg, job_id=job_id, **kwargs)

    monkeypatch.setattr(run_scheduler_once, "run_once", fail_retry)
    code = main(["--sweep", "--enqueue-today"], settings=settings)
    assert code != 0
    output = json.loads(capsys.readouterr().out)
    assert {"swept", "succeeded", "failed", "skipped"} <= output.keys()
    with sqlite3.connect(db_path) as db:
        bad = db.execute(
            "SELECT status, error_code, lease_until FROM job_runs WHERE id=?", (first,)
        ).fetchone()
        progressed = db.execute("SELECT status FROM job_runs WHERE id=?", (second,)).fetchone()
        retry = db.execute(
            "SELECT status, error_code, lease_until FROM job_runs WHERE id=?", (retry_id,)
        ).fetchone()
        today = db.execute(
            "SELECT status FROM job_runs WHERE job_type='DAILY_COLLECTION' "
            "AND id NOT IN (?, ?, ?) LIMIT 1",
            (first, second, retry_id),
        ).fetchone()
    assert bad == ("FAILED", "invalid_collection_config", None)
    assert progressed == ("SUCCESS",)
    assert retry[0] == "FAILED" and retry[1] == "internal_error"
    assert retry[2] is not None and datetime.fromisoformat(retry[2]) > datetime.now(UTC)
    assert today == ("SUCCESS",)


def test_invalid_scheduler_setting_reports_domain_code(monkeypatch, capsys) -> None:
    monkeypatch.setenv("SCHEDULER_POLL_SECONDS", "0")
    assert main(["--enqueue-today"]) == 2
    assert capsys.readouterr().err.strip() == "invalid_collection_config"


def test_unexpected_cli_error_keeps_internal_code(monkeypatch, capsys) -> None:
    """非领域异常不泄露内部文本，仍归为 internal_error。"""
    from app.devtools import run_scheduler_once

    def broken(*args, **kwargs):
        raise RuntimeError("private failure detail")

    monkeypatch.setattr(run_scheduler_once, "run_once", broken)
    assert main(["--enqueue-today"]) == 2
    assert capsys.readouterr().err.strip() == "internal_error"


def test_source_parser_rejects_keyword_in_other_modes() -> None:
    parser = build_parser()
    assert parser.parse_args(
        ["--enqueue-today", "--source", "keyword", "--keyword", "心理学"]
    ).keyword == ["心理学"]
    assert main(["--enqueue-today", "--source", "popular", "--keyword", "心理学"]) == 2


def test_cli_offline_enqueue_today_uses_real_assembly(tmp_path, monkeypatch, capsys) -> None:
    """从真实 CLI 入口装配数据库与父任务，假 crawler 保证不联网。"""
    import json
    from unittest.mock import Mock

    from pydantic import SecretStr

    from app.adapters import bilibili_http

    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = ((), False)
    crawler.list_weekly_issues.return_value = []
    crawler.search_by_keyword.return_value = []
    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", lambda *a, **kw: crawler)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
        scheduler_poll_seconds="5",
        scheduler_lease_seconds="300",
        scheduler_max_attempts="3",
    )
    assert main(["--enqueue-today"], settings=settings) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["state"] == "SUCCESS"
    assert crawler.fetch_popular_bvids.call_count == 1
    assert crawler.list_weekly_issues.call_count == 1
    import sqlite3

    with sqlite3.connect(tmp_path / "cases.sqlite3") as db:
        first_snapshot = db.execute(
            "SELECT checkpoint_json FROM job_steps WHERE job_id=?", (first["job_id"],)
        ).fetchone()[0]
    assert main(["--enqueue-today"], settings=settings) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["job_id"] == first["job_id"]
    import sqlite3

    with sqlite3.connect(tmp_path / "cases.sqlite3") as db:
        rows = db.execute(
            "SELECT id, status FROM job_runs WHERE job_type='DAILY_COLLECTION'"
        ).fetchall()
        snapshot = db.execute(
            "SELECT checkpoint_json FROM job_steps WHERE job_id=?", (first["job_id"],)
        ).fetchone()[0]
    assert len(rows) == 1
    assert (
        json.loads(snapshot)["api_payload_hash"] == json.loads(first_snapshot)["api_payload_hash"]
    )
    saved = json.loads(snapshot)
    assert saved["api_payload"]["sources"] == ["popular", "weekly"]
    assert "weekly_issue" not in saved["api_payload"]
    assert saved["api_payload_hash"]
    print(
        f"CLI offline: parent={first['job_id']} state={first['state']} "
        "popular_calls=1 weekly_calls=1"
    )


def test_cli_offline_action_required_finishes_parent_and_keeps_stable_exit(
    tmp_path, monkeypatch, capsys
) -> None:
    """假 crawler 触发风控错误时，真实 SQLite 父子任务终结且 CLI 返回稳定码。"""
    import sqlite3

    from pydantic import SecretStr

    from app.adapters import bilibili_http
    from app.domain.entities import DomainError

    class OfflineCrawler:
        def fetch_popular_bvids(self, *, page: int, page_size: int):
            return ("BV1aaaaaaaaa",), False

        def list_weekly_issues(self):
            return ()

        def fetch_video(self, url: str):
            raise DomainError("bilibili_action_required")

    monkeypatch.setattr(
        bilibili_http, "BilibiliHttpAdapter", lambda *args, **kwargs: OfflineCrawler()
    )
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
        scheduler_poll_seconds="5",
        scheduler_lease_seconds="300",
        scheduler_max_attempts="3",
    )

    from app.devtools import run_scheduler_once

    with pytest.raises(DomainError) as error:
        run_scheduler_once.run_once(settings, enqueue_today=True)
    assert error.value.code == "bilibili_action_required"
    monkeypatch.setattr(
        run_scheduler_once,
        "run_once",
        lambda *args, **kwargs: (_ for _ in ()).throw(DomainError("bilibili_action_required")),
    )
    assert main(["--enqueue-today"], settings=settings) == 2
    assert capsys.readouterr().err.strip() == "bilibili_action_required"
    with sqlite3.connect(tmp_path / "cases.sqlite3") as db:
        parent = db.execute(
            "SELECT status, error_code, lease_until FROM job_runs WHERE job_type='DAILY_COLLECTION'"
        ).fetchone()
        child = db.execute(
            "SELECT status, error_code, lease_until FROM job_runs WHERE job_type='COLLECTION'"
        ).fetchone()
    assert parent == ("FAILED", "bilibili_action_required", None)
    assert child == ("FAILED", "bilibili_action_required", None)


@pytest.mark.parametrize("resume_mode", ("cli", "poller", "sweep-running", "sweep-failed"))
def test_cli_resumes_expired_sqlite_parent_and_child(
    tmp_path, monkeypatch, capsys, resume_mode
) -> None:
    """真实中断留下过期父子租约时，重入跳过已处理项并完成原候选顺序。"""
    import hashlib
    import json
    import sqlite3
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import Mock

    from pydantic import SecretStr

    from app.adapters import bilibili_http
    from app.domain.entities import (
        AnalysisConclusion,
        EvidenceRef,
        RecordedComment,
        StructuredCaseAnalysis,
        TranscriptSegment,
    )

    clock = _scheduler_clock(monkeypatch)
    now = clock.now()
    bvids = ["BV1aaaaaaaaa", "BV1bbbbbbbbb", "BV1ccccccccc"]
    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = (tuple(bvids), False)
    crawler.list_weekly_issues.return_value = []
    crawler.fetch_comments.side_effect = lambda bvid: [
        RecordedComment(
            external_comment_id=f"comment-{bvid}",
            video_ref=bvid,
            parent_external_comment_id=None,
            author_hash="a" * 64,
            content="测试评论",
            like_count=1,
            published_at=now,
            collected_at=now,
        )
    ]
    calls = []

    def fetch_video(url):
        bvid = url.rsplit("/", 1)[-1]
        calls.append(bvid)
        if bvid == bvids[1] and calls.count(bvid) == 1:
            raise KeyboardInterrupt("模拟采集中途强杀")
        return SimpleNamespace(
            platform="bilibili",
            external_id=bvid,
            canonical_url=f"https://www.bilibili.com/video/{bvid}",
            title="测试标题",
            author="测试作者",
            description="测试描述",
            transcript=SimpleNamespace(
                text="测试文案",
                source="OFFICIAL",
                segments=(
                    TranscriptSegment(
                        seq=0, start_ms=0, end_ms=1000, text="测试文案", source="OFFICIAL"
                    ),
                ),
            ),
            collected_at=now,
            published_at=now,
            views=1,
            likes=1,
            content_hash=hashlib.sha256(bvid.encode()).hexdigest(),
            raw_metadata_json="{}",
            retention="PERMANENT",
            tags=("心理学",),
        )

    crawler.fetch_video.side_effect = fetch_video
    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", lambda *a, **kw: crawler)

    class FakeAnalysisLLM:
        def generate_metered(self, messages, schema, task_type, request_id):
            source = json.loads(messages[-1].content)["sources"][0]
            return SimpleNamespace(
                output=StructuredCaseAnalysis(
                    summary="已分析",
                    conclusions=(
                        AnalysisConclusion(
                            text="可回指结论",
                            confidence=0.9,
                            evidence=(
                                EvidenceRef(
                                    kind=source["kind"],
                                    source_id=source["source_id"],
                                    field=source["field"],
                                ),
                            ),
                        ),
                    ),
                    categories=(),
                    term_labels=(),
                )
            )

    from app import main as app_main
    from app.adapters import openai_compatible_llm

    monkeypatch.setattr(
        openai_compatible_llm, "OpenAICompatibleLLM", lambda _settings: FakeAnalysisLLM()
    )
    monkeypatch.setattr(app_main, "_AuditedOpenAICompatibleLLM", lambda llm, *_args: llm)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
        scheduler_lease_seconds="120",
        scheduler_max_attempts="3",
        llm_provider="openai_compatible",
        llm_api_key=SecretStr("k" * 32),
        llm_api_key_source="generic",
        llm_input_price_per_million=0,
        llm_output_price_per_million=0,
        llm_price_source="test fake",
    )
    with pytest.raises(KeyboardInterrupt):
        main(["--enqueue-today", "--source", "popular"], settings=settings)
    db_path = tmp_path / "cases.sqlite3"
    with sqlite3.connect(db_path) as db:
        parent_id, status = db.execute(
            "SELECT id, status FROM job_runs WHERE job_type='DAILY_COLLECTION'"
        ).fetchone()
        checkpoint = json.loads(
            db.execute(
                "SELECT checkpoint_json FROM job_steps WHERE job_id=? AND step_name='COLLECT'",
                (parent_id,),
            ).fetchone()[0]
        )
        child = db.execute(
            "SELECT id, status, lease_until FROM job_runs "
            "WHERE job_type='COLLECTION' AND status='RUNNING'"
        ).fetchone()
        parent_lease, parent_attempt = db.execute(
            "SELECT lease_until, attempt FROM job_runs WHERE id=?", (parent_id,)
        ).fetchone()
        child_attempt = db.execute(
            "SELECT attempt FROM job_runs WHERE id=?", (child[0],)
        ).fetchone()[0]
        assert status == "RUNNING" and child is not None and child[1] == "RUNNING"
        # 中断后的有效租约不得超过配置的120秒，否则等待130秒仍无法重领。
        assert datetime.fromisoformat(parent_lease) <= now + timedelta(seconds=121)
        assert datetime.fromisoformat(child[2]) <= now + timedelta(seconds=121)
        assert checkpoint["candidates"] == bvids
        assert checkpoint["processed"] == [bvids[0]]
        assert checkpoint["counts"]["success"] == 1
        old_lease = (now - timedelta(seconds=1)).isoformat()
        db.execute(
            "UPDATE job_runs SET lease_until=? WHERE id IN (?, ?)",
            (old_lease, parent_id, child[0]),
        )
        if resume_mode == "sweep-failed":
            # 真 SQLite 中将父任务置为退避已到期的 FAILED，checkpoint 保持原始非空状态。
            db.execute(
                "UPDATE job_runs SET status='FAILED', error_code='temporary_error' WHERE id=?",
                (parent_id,),
            )
        assert all(
            row[0] < clock.now().isoformat()
            for row in db.execute(
                "SELECT lease_until FROM job_runs WHERE id IN (?, ?)",
                (parent_id, child[0]),
            )
        )
    if resume_mode == "cli":
        assert main(["--job-id", parent_id], settings=settings) == 0
        assert json.loads(capsys.readouterr().out)["state"] == "SUCCESS"
    elif resume_mode == "poller":
        from sqlalchemy import create_engine

        from app.db.session import create_session_factory
        from app.devtools.run_scheduler_once import run_once
        from app.repositories.api import ApiReadRepository
        from app.repositories.jobs import JobRepository
        from app.scheduler.main import poll_due_jobs

        engine = create_engine(f"sqlite:///{db_path.as_posix()}")
        factory = create_session_factory(engine)
        jobs = JobRepository(factory, clock)
        api = ApiReadRepository(factory)
        assert (
            poll_due_jobs(
                clock.now(),
                settings=settings,
                jobs=jobs,
                api=api,
                consume=lambda job, _kind, token: run_once(settings, job_id=job, lease_token=token),
            )
            == 1
        )
        engine.dispose()
    else:
        assert main(["--sweep"], settings=settings) == 0
        assert json.loads(capsys.readouterr().out)["swept"] == 1
    assert calls == [bvids[0], bvids[1], bvids[1], bvids[2]]
    with sqlite3.connect(db_path) as db:
        final = json.loads(
            db.execute(
                "SELECT checkpoint_json FROM job_steps WHERE job_id=? AND step_name='COLLECT'",
                (parent_id,),
            ).fetchone()[0]
        )
        parent_state = db.execute(
            "SELECT status FROM job_runs WHERE id=?", (parent_id,)
        ).fetchone()[0]
        child_state = db.execute("SELECT status FROM job_runs WHERE id=?", (child[0],)).fetchone()[
            0
        ]
        assert parent_state == child_state == "SUCCESS"
        assert (
            db.execute("SELECT attempt FROM job_runs WHERE id=?", (parent_id,)).fetchone()[0]
            == parent_attempt + 1
        )
        assert (
            db.execute("SELECT attempt FROM job_runs WHERE id=?", (child[0],)).fetchone()[0]
            == child_attempt + 1
        )
        for table in ("video_cases", "video_tags", "video_comments", "transcript_segments"):
            relation = (
                ""
                if table == "video_cases"
                else (f" JOIN video_cases ON {table}.case_id = video_cases.id")
            )
            total, distinct = db.execute(
                f"SELECT count(*), count(DISTINCT video_cases.external_id) FROM {table}{relation}"
            ).fetchone()
            expected = 0 if table == "video_comments" else len(bvids)
            assert total == distinct == expected
    assert final["candidates"] == bvids
    assert final["processed"] == bvids
    assert final["counts"] == {
        "success": 3,
        "skipped": 0,
        "failed": 0,
        "not_run_quota": 0,
    }


@pytest.mark.parametrize(
    "source,extra",
    [
        ("popular", []),
        ("weekly", []),
        ("keyword", ["--keyword", "心理学"]),
    ],
)
def test_cli_manual_source_has_distinct_key(tmp_path, monkeypatch, capsys, source, extra) -> None:
    """显式单次来源使用不同自然键，且只进入选定候选通道。"""
    import sqlite3
    from unittest.mock import Mock

    from pydantic import SecretStr

    from app.adapters import bilibili_http

    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = ((), False)
    crawler.list_weekly_issues.return_value = [(392, 2)]
    crawler.fetch_weekly_issue_bvids.return_value = []
    crawler.search_by_keyword.return_value = []
    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", lambda *a, **kw: crawler)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    assert main(["--enqueue-today", "--source", source, *extra], settings=settings) == 0
    capsys.readouterr()
    with sqlite3.connect(tmp_path / "cases.sqlite3") as db:
        key = db.execute(
            "SELECT idempotency_key FROM job_runs WHERE job_type='DAILY_COLLECTION'"
        ).fetchone()[0]
    assert f":{source}:" in key
    if source == "popular":
        crawler.list_weekly_issues.assert_not_called()
    elif source == "weekly":
        crawler.fetch_popular_bvids.assert_not_called()
    else:
        crawler.fetch_popular_bvids.assert_not_called()
        crawler.list_weekly_issues.assert_not_called()


def test_bg04_real_scheduler_link_runs_collect_transcript_analyze(
    tmp_path, monkeypatch, capsys
) -> None:
    """真实调度入口按COLLECT→TRANSCRIPT→ANALYZE收口并激活当前分析。"""
    import json
    import sqlite3
    from types import SimpleNamespace
    from unittest.mock import Mock

    from pydantic import SecretStr

    from app.adapters import bilibili_http
    from app.domain.entities import AnalysisConclusion, EvidenceRef, StructuredCaseAnalysis

    bvid = "BV1aaaaaaaaa"
    now = _scheduler_clock(monkeypatch).now()
    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = ((bvid,), False)
    crawler.list_weekly_issues.return_value = []
    crawler.fetch_comments.return_value = ()
    crawler.fetch_video.return_value = SimpleNamespace(
        platform="bilibili",
        external_id=bvid,
        canonical_url=f"https://www.bilibili.com/video/{bvid}",
        title="测试标题",
        author=None,
        description="测试简介",
        tags=(),
        transcript=SimpleNamespace(text=None, source="NONE", segments=()),
        collected_at=now,
        published_at=None,
        views=1,
        likes=1,
        content_hash="a" * 64,
        raw_metadata_json="{}",
        retention="PERMANENT",
    )
    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", lambda *a, **kw: crawler)

    class FakeAnalysisLLM:
        def __init__(self):
            self.calls = 0

        def generate_metered(self, messages, schema, task_type, request_id):
            self.calls += 1
            payload = json.loads(messages[-1].content)
            source = payload["sources"][0]
            return SimpleNamespace(
                output=StructuredCaseAnalysis(
                    summary="已分析",
                    conclusions=(
                        AnalysisConclusion(
                            text="存在可回指的分析结论",
                            confidence=0.9,
                            evidence=(
                                EvidenceRef(
                                    kind=source["kind"],
                                    source_id=source["source_id"],
                                    field=source["field"],
                                ),
                            ),
                        ),
                    ),
                    categories=(),
                    term_labels=(),
                )
            )

    fake_llm = FakeAnalysisLLM()
    from app import main as app_main
    from app.adapters import openai_compatible_llm

    monkeypatch.setattr(openai_compatible_llm, "OpenAICompatibleLLM", lambda _settings: fake_llm)
    monkeypatch.setattr(app_main, "_AuditedOpenAICompatibleLLM", lambda llm, *_args: llm)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
        llm_provider="openai_compatible",
        llm_api_key=SecretStr("k" * 32),
        llm_api_key_source="generic",
        llm_input_price_per_million=0,
        llm_output_price_per_million=0,
        llm_price_source="test fake",
    )

    assert main(["--enqueue-today", "--source", "popular"], settings=settings) == 0
    parent_id = json.loads(capsys.readouterr().out)["job_id"]
    with sqlite3.connect(tmp_path / "cases.sqlite3") as db:
        child_id = db.execute("SELECT id FROM job_runs WHERE job_type='COLLECTION'").fetchone()[0]
        steps = db.execute(
            "SELECT step_name,status FROM job_steps WHERE job_id=? ORDER BY rowid",
            (child_id,),
        ).fetchall()
        analysis = db.execute("SELECT status,source_case_revision FROM case_analyses").fetchone()
        states = db.execute(
            "SELECT status FROM job_runs WHERE id IN (?,?) ORDER BY job_type",
            (child_id, parent_id),
        ).fetchall()
        current = db.execute(
            "SELECT current_analysis_id,analysis_stale FROM video_cases"
        ).fetchone()
    assert [step[0] for step in steps] == ["COLLECT", "TRANSCRIPT", "ANALYZE"]
    assert all(step[1] == "SUCCESS" for step in steps)
    assert analysis == ("SUCCESS", 1)
    assert states == [("SUCCESS",), ("SUCCESS",)]
    assert current[0] is not None and current[1] == 0
    assert fake_llm.calls == 1


def _bg04_scheduler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """装配临时真实库和调度入口，仅替换外部采集、LLM与时钟。"""
    import json
    import sqlite3
    from collections.abc import Sequence
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import Mock

    from pydantic import SecretStr

    from app import main as app_main
    from app.adapters import asr, bilibili_http, openai_compatible_llm
    from app.db.session import create_db_engine, create_session_factory
    from app.devtools import collect_by_keyword
    from app.devtools.run_scheduler_once import run_once
    from app.domain.entities import (
        AnalysisConclusion,
        EvidenceRef,
        Message,
        RecordedComment,
        StructuredCaseAnalysis,
        TranscriptSegment,
    )
    from app.repositories.api import ApiReadRepository

    now = datetime(2026, 10, 14, 1, tzinfo=UTC)
    bvid = "BV1aaaaaaaaa"
    clock = SimpleNamespace(now=lambda: now)
    monkeypatch.setattr(collect_by_keyword, "_SystemClock", lambda: clock)
    crawler = Mock()
    crawler.fetch_popular_bvids.return_value = ((bvid,), False)
    crawler.list_weekly_issues.return_value = []
    crawler.fetch_comments.return_value = (
        RecordedComment(
            external_comment_id="comment-1",
            video_ref=bvid,
            parent_external_comment_id=None,
            author_hash="a" * 64,
            content="测试评论",
            like_count=1,
            published_at=now,
            collected_at=now,
        ),
    )
    crawler.fetch_video.return_value = SimpleNamespace(
        platform="bilibili",
        external_id=bvid,
        canonical_url=f"https://www.bilibili.com/video/{bvid}",
        title="测试标题",
        author=None,
        description="测试简介",
        tags=("心理学",),
        transcript=SimpleNamespace(
            text="测试字幕",
            source="OFFICIAL",
            segments=(
                TranscriptSegment(
                    seq=0, start_ms=0, end_ms=1000, text="测试字幕", source="OFFICIAL"
                ),
            ),
        ),
        collected_at=now,
        published_at=None,
        views=1,
        likes=1,
        content_hash="a" * 64,
        raw_metadata_json="{}",
        retention="PERMANENT",
    )
    fake_asr = Mock()
    monkeypatch.setattr(asr, "FasterWhisperAsrAdapter", lambda _settings: fake_asr)
    monkeypatch.setattr(bilibili_http, "BilibiliHttpAdapter", lambda *a, **kw: crawler)

    class FakeAnalysisLLM:
        """生成可回指证据，允许在生成边界注入错误或真实失租。"""

        def __init__(self) -> None:
            self.calls = 0
            self.before_generate = lambda: None
            self.error: Exception | None = None

        def generate_metered(
            self,
            messages: Sequence[Message],
            schema: type[StructuredCaseAnalysis],
            task_type: str,
            request_id: str,
        ) -> SimpleNamespace:
            """返回结构化分析；回调在采集提交后、分析保存前执行。"""
            self.calls += 1
            self.before_generate()
            if self.error is not None:
                raise self.error
            source = json.loads(messages[-1].content)["sources"][0]
            return SimpleNamespace(
                output=StructuredCaseAnalysis(
                    summary="已分析",
                    conclusions=(
                        AnalysisConclusion(
                            text="可回指的分析结论",
                            confidence=0.9,
                            evidence=(
                                EvidenceRef(
                                    kind=source["kind"],
                                    source_id=source["source_id"],
                                    field=source["field"],
                                ),
                            ),
                        ),
                    ),
                    categories=(),
                    term_labels=(),
                )
            )

    llm = FakeAnalysisLLM()
    monkeypatch.setattr(openai_compatible_llm, "OpenAICompatibleLLM", lambda _settings: llm)
    monkeypatch.setattr(app_main, "_AuditedOpenAICompatibleLLM", lambda value, *_args: value)
    settings = Settings(
        _env_file=None,
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_daily_enabled=True,
        bilibili_asr_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
        llm_provider="openai_compatible",
        llm_api_key=SecretStr("k" * 32),
        llm_api_key_source="generic",
        llm_input_price_per_million=0,
        llm_output_price_per_million=0,
        llm_price_source="test fake",
    )
    path = tmp_path / "cases.sqlite3"
    url = f"sqlite:///{path.as_posix()}"
    collect_by_keyword._upgrade_database(url)

    def new_job(key: str) -> str:
        """用真实受理仓储建立独立COLLECTION作业以触发重复分支。"""
        engine = create_db_engine(url)
        try:
            api = ApiReadRepository(create_session_factory(engine))
            accepted, _ = api.accept_job(
                job_type="COLLECTION",
                step_name="COLLECT",
                idempotency_key=key,
                payload_hash="b" * 64,
                scheduled_for=now,
                payload={"url": bvid},
            )
            return str(accepted["job_id"])
        finally:
            engine.dispose()

    def query(sql: str, params: tuple = ()) -> list[tuple]:
        """读取临时库状态；测试注入也使用真实SQLite提交。"""
        with sqlite3.connect(path) as db:
            return db.execute(sql, params).fetchall()

    tables = ("video_cases", "video_tags", "video_comments", "transcript_segments")

    def counts(extra: tuple[str, ...] = ()) -> dict[str, int]:
        """分别取表行数，防止总量抵消掩盖证据丢失。"""
        return {table: query(f"SELECT count(*) FROM {table}")[0][0] for table in (*tables, *extra)}

    def run(job: str) -> dict[str, object]:
        """直接调用真实调度入口，保留领域错误供断言。"""
        return run_once(settings, job_id=job)

    return SimpleNamespace(
        llm=llm,
        clock=clock,
        crawler=crawler,
        asr=fake_asr,
        settings=settings,
        path=path,
        new_job=new_job,
        query=query,
        counts=counts,
        run=run,
        run_once=run_once,
    )


def test_bg04_duplicate_branch_still_runs_analyze(tmp_path, monkeypatch) -> None:
    """已有采集证据但无current时，duplicate必须继续分析并激活。"""
    from app.domain.entities import DomainError

    env = _bg04_scheduler(tmp_path, monkeypatch)
    env.llm.error = RuntimeError("生成失败")
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        env.run(env.new_job("bg04-initial"))
    env.llm.error = None
    env.llm.calls = 0
    before = env.counts()
    job = env.new_job("bg04-duplicate")
    assert env.run(job)["state"] == "SUCCESS"
    assert env.query("SELECT step_name FROM job_steps WHERE job_id=? ORDER BY rowid", (job,)) == [
        ("COLLECT",),
        ("TRANSCRIPT",),
        ("ANALYZE",),
    ]
    assert env.llm.calls == 1
    assert env.query("SELECT current_analysis_id,analysis_stale FROM video_cases")[0][0] is not None
    assert env.counts() == before


def test_bg04_valid_current_skips_llm_on_rerun(tmp_path, monkeypatch) -> None:
    """有效current重入不生成模型调用，也不新增分析行。"""
    env = _bg04_scheduler(tmp_path, monkeypatch)
    env.run(env.new_job("bg04-initial"))
    before = env.counts(("case_analyses",))
    current = env.query("SELECT current_analysis_id FROM video_cases")
    env.llm.calls = 0
    assert env.run(env.new_job("bg04-rerun"))["state"] == "SUCCESS"
    assert env.llm.calls == 0
    assert env.counts(("case_analyses",)) == before
    assert env.query("SELECT current_analysis_id FROM video_cases") == current


def test_bg04_expired_current_only_reruns_analyze(tmp_path, monkeypatch) -> None:
    """真实成功采集checkpoint恢复时，只补过期分析，评论字幕和配额不变。"""
    from app.domain.entities import DomainError

    env = _bg04_scheduler(tmp_path, monkeypatch)
    env.run(env.new_job("bg04-initial"))
    env.query("UPDATE video_cases SET revision=revision+1,analysis_stale=1")
    env.llm.error = RuntimeError("中断分析")
    job = env.new_job("bg04-stale")
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        env.run(job)
    before = env.counts(("usage_events", "case_analyses"))
    assert all(before[t] > 0 for t in ("video_comments", "transcript_segments"))
    # 沿用既有续跑契约：FAILED且截止时间已到；NULL表示没有排定自动重试。
    env.query("UPDATE job_runs SET lease_until='2000-01-01 00:00:00.000000' WHERE id=?", (job,))
    env.crawler.reset_mock()
    env.asr.reset_mock()
    env.llm.calls = 0
    env.llm.error = None
    assert env.run(job)["state"] == "SUCCESS"
    after = env.counts(("usage_events", "case_analyses"))
    assert {k: v for k, v in after.items() if k != "case_analyses"} == {
        k: v for k, v in before.items() if k != "case_analyses"
    }
    assert after["case_analyses"] == before["case_analyses"] + 1
    assert env.llm.calls == 1
    assert env.crawler.mock_calls == []
    assert env.asr.mock_calls == []
    assert env.query("SELECT analysis_stale FROM video_cases") == [(0,)]


def test_bg04_analysis_failure_keeps_collected_tables_and_marks_failed(
    tmp_path, monkeypatch
) -> None:
    """生成失败保留采集完成时的四表快照，主任务和分析任务均失败。"""
    from app.domain.entities import DomainError

    env = _bg04_scheduler(tmp_path, monkeypatch)
    before = {}

    def fail_generation() -> None:
        before.update(env.counts(("case_analyses",)))
        raise RuntimeError("模拟模型失败")

    env.llm.before_generate = fail_generation
    job = env.new_job("bg04-failure")
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        env.run(job)
    assert before == {
        "video_cases": 1,
        "video_tags": 1,
        "video_comments": 1,
        "transcript_segments": 1,
        "case_analyses": 0,
    }
    assert env.counts(("case_analyses",)) == before
    assert env.query("SELECT status,error_code FROM job_runs WHERE id=?", (job,)) == [
        ("FAILED", "analysis_generation_failed"),
    ]
    assert env.query("SELECT count(*) FROM case_analyses") == [(0,)]
    assert env.query("SELECT status,error_code FROM job_runs WHERE job_type='CASE_ANALYSIS'") == [
        ("FAILED", "analysis_generation_failed"),
    ]
    assert env.query("SELECT current_analysis_id FROM video_cases") == [(None,)]


def _assert_bg04_expiry_commits_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loss_stage: str
) -> None:
    """断言生成后或保存后自然到期时，五表及任务/步骤快照没有后续提交。"""
    from datetime import UTC, datetime

    from app.domain.entities import DomainError
    from app.repositories.cases import AnalysisRepository

    scenario_path = tmp_path / loss_stage
    scenario_path.mkdir()
    with monkeypatch.context() as scoped:
        scenario = _bg04_scheduler(scenario_path, scoped)
        scenario_job = scenario.new_job(loss_stage)
        snapshots = {}

        def expire() -> None:
            """推进受控钟越过原租约，不改变令牌和数据库中的租约值。"""
            scenario.clock.now = lambda: datetime(2026, 10, 14, 2, tzinfo=UTC)

        def before_generation() -> None:
            """冻结失租前五表及任务/步骤状态，拦截流水线旧钟导致的后续提交。"""
            snapshots["tables"] = scenario.counts(("case_analyses",))
            snapshots["jobs"] = scenario.query(
                "SELECT id,status,finished_at,error_code FROM job_runs ORDER BY id"
            )
            snapshots["steps"] = sorted(scenario.query("SELECT * FROM job_steps"))
            if loss_stage == "generation-expiry":
                expire()

        scenario.llm.before_generate = before_generation
        if loss_stage == "persistence-expiry":
            original_save = AnalysisRepository.save_case_analysis

            def save_then_expire(self, *args, **kwargs):
                """让真实08仓储完成内部保存，再制造外层提交前到期。"""
                result = original_save(self, *args, **kwargs)
                expire()
                return result

            scoped.setattr(AnalysisRepository, "save_case_analysis", save_then_expire)
        with pytest.raises(DomainError, match="lease_conflict"):
            scenario.run(scenario_job)
        assert scenario.counts(("case_analyses",)) == snapshots["tables"]
        assert (
            scenario.query("SELECT id,status,finished_at,error_code FROM job_runs ORDER BY id")
            == snapshots["jobs"]
        )
        assert sorted(scenario.query("SELECT * FROM job_steps")) == snapshots["steps"]
        assert scenario.query("SELECT current_analysis_id FROM video_cases") == [(None,)]


def test_bg04_lost_lease_commits_nothing(tmp_path, monkeypatch) -> None:
    """生成期间真实撤销采集租约后，四表和分析表都不再提交。"""
    from app.domain.entities import DomainError

    env = _bg04_scheduler(tmp_path, monkeypatch)
    before = {}
    job = env.new_job("bg04-lost-lease")

    def lose_lease() -> None:
        before.update(env.counts(("case_analyses",)))
        env.query("UPDATE job_runs SET lease_until='2000-01-01 00:00:00.000000' WHERE id=?", (job,))

    env.llm.before_generate = lose_lease
    with pytest.raises(DomainError, match="lease_conflict"):
        env.run(job)
    assert len(before) == 5
    assert env.counts(("case_analyses",)) == before
    assert env.query("SELECT current_analysis_id FROM video_cases") == [(None,)]

    # 两个自然到期场景属于失租：保持严格快照比较，避免混入生成失败用例。
    for loss_stage in ("generation-expiry", "persistence-expiry"):
        _assert_bg04_expiry_commits_nothing(tmp_path, monkeypatch, loss_stage)


def test_bg04_daily_parent_not_success_until_child_chain_succeeds(tmp_path, monkeypatch) -> None:
    """子链分析失败时，真实每日父任务不能提前成功。"""
    from app.domain.entities import DomainError

    env = _bg04_scheduler(tmp_path, monkeypatch)
    env.llm.error = RuntimeError("子链分析失败")
    with pytest.raises(DomainError, match="analysis_generation_failed"):
        env.run_once(env.settings, enqueue_today=True, source="popular")
    assert env.llm.calls == 1
    assert env.query("SELECT status,error_code FROM job_runs WHERE job_type='COLLECTION'") == [
        ("FAILED", "analysis_generation_failed"),
    ]
    assert env.query("SELECT status FROM job_runs WHERE job_type='DAILY_COLLECTION'") == [
        ("FAILED",)
    ]
