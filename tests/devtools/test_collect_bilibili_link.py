from unittest.mock import Mock

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.devtools import collect_bilibili_link as cli


def _settings(tmp_path, **changes):
    values = {"data_path": str(tmp_path), "bilibili_http_enabled": False, **changes}
    return Settings(**values)


def test_disabled_gate_does_not_migrate_construct_client_or_write_db(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda *a, **k: calls.append("client"))
    monkeypatch.setattr(cli, "_upgrade_database", lambda *a: calls.append("migration"))
    result = cli.main(
        ["--url", "BV1xx411c7mD", "--comment-limit", "5"], settings=_settings(tmp_path)
    )
    assert result == 2
    assert calls == []
    assert capsys.readouterr().err.strip() == "invalid_collection_config"


def test_enabled_without_hmac_fails_before_migration_or_client(tmp_path, monkeypatch, capsys):
    calls = []
    settings = Settings.model_construct(
        data_path=str(tmp_path),
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=None,
    )
    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda *a, **k: calls.append("client"))
    monkeypatch.setattr(cli, "_upgrade_database", lambda *a: calls.append("migration"))
    assert cli.main(
        ["--url", "BV1xx411c7mD", "--comment-limit", "5"], settings=settings
    ) == 2
    assert calls == []
    assert capsys.readouterr().err.strip() == "invalid_collection_config"


def test_invalid_comment_limit_returns_code_without_running_collection(
    tmp_path, monkeypatch, capsys
):
    settings = _settings(
        tmp_path,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    monkeypatch.setattr(cli, "_run_collection", lambda *a: pytest.fail("must not collect"))
    assert cli.main(
        ["--url", "BV1xx411c7mD", "--comment-limit", "101"], settings=settings
    ) == 2
    assert capsys.readouterr().err.strip() == "invalid_limit"


def test_enabled_cli_prints_only_six_fields(tmp_path, monkeypatch, capsys):
    settings = _settings(
        tmp_path,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    result = {
        "job_id": "j", "case_id": "c", "duplicate": False, "status": "SUCCESS",
        "transcript_source": "NONE", "comment_count": 0,
    }
    engine = Mock()
    calls = []
    monkeypatch.setattr(cli, "_upgrade_database", lambda url: calls.append(("migration", url)))
    monkeypatch.setattr(cli, "create_db_engine", lambda url: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda value: "factory")
    monkeypatch.setattr(cli, "ApiReadRepository", lambda factory: "api")
    monkeypatch.setattr(cli, "JobRepository", lambda factory, clock: "jobs")
    monkeypatch.setattr(cli, "CaseRepository", lambda factory, clock: "cases")
    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda settings, asr=None: "crawler")
    monkeypatch.setattr(
        "app.agents.collection.collect_bilibili_link",
        lambda command, **kwargs: calls.append(("application", command, kwargs)) or result,
    )
    assert cli.main(["--url", "BV1xx411c7mD", "--comment-limit", "5"], settings=settings) == 0
    output = capsys.readouterr().out
    assert "BV1xx411c7mD" not in output and "private title" not in output
    keys = ("job_id", "case_id", "duplicate", "status", "transcript_source", "comment_count")
    assert all(key in output for key in keys)
    assert calls[0][0] == "migration"
    assert calls[1][0] == "application"
    assert calls[1][2]["crawler"] == "crawler"
    engine.dispose.assert_called_once_with()


def test_enabled_cli_runs_real_url_through_injected_dns_and_peer(tmp_path, monkeypatch, capsys):
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    settings = _settings(
        tmp_path,
        bilibili_http_enabled=True,
        bilibili_author_hmac_secret=SecretStr("x" * 32),
    )
    url = "https://www.bilibili.com/video/BV1xx411c7mD?from=cli"
    engine = Mock()
    received = {}

    def handler(request):
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"title": "鏍囬", "stat": {}}})
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json={"code": 0, "data": []})
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": 0, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})

    crawler = BilibiliHttpAdapter(
        settings, transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8", sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    monkeypatch.setattr(cli, "_upgrade_database", lambda url: None)
    monkeypatch.setattr(cli, "create_db_engine", lambda url: engine)
    monkeypatch.setattr(cli, "create_session_factory", lambda value: "factory")
    monkeypatch.setattr(cli, "ApiReadRepository", lambda factory: "api")
    monkeypatch.setattr(cli, "JobRepository", lambda factory, clock: "jobs")
    monkeypatch.setattr(cli, "CaseRepository", lambda factory, clock: "cases")
    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda settings, asr=None: crawler)

    def collect(command, **kwargs):
        received["url"] = command.url
        received["video"] = kwargs["crawler"].fetch_video(command.url)
        return {"job_id": "j", "case_id": "c", "duplicate": False, "status": "SUCCESS",
                "transcript_source": "NONE", "comment_count": 0}

    monkeypatch.setattr("app.agents.collection.collect_bilibili_link", collect)
    assert cli.main(["--url", url, "--comment-limit", "5"], settings=settings) == 0
    assert received["url"] == url
    assert received["video"].external_id == "BV1xx411c7mD"
    assert received["video"].canonical_url == "https://www.bilibili.com/video/BV1xx411c7mD"
    engine.dispose.assert_called_once_with()
    assert '"status":"SUCCESS"' in capsys.readouterr().out


def test_run_collection_uses_real_repositories_and_returns_six_fields(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from app.domain.entities import RecordedVideo, TranscriptPayload

    class Crawler:
        def fetch_video(self, video_ref):
            return RecordedVideo(
                platform="bilibili", external_id="BV1xx411c7mD",
                canonical_url="https://www.bilibili.com/video/BV1xx411c7mD",
                title="\u6807\u9898", author=None, description=None, tags=(),
                transcript=TranscriptPayload(
                    video_ref="BV1xx411c7mD", text=None, source="NONE", segments=(),
                    is_complete=False, quality_code="NO_SUBTITLE",
                ),
                published_at=None, collected_at=datetime.now(UTC), views=None, likes=None,
                content_hash="a" * 64, raw_metadata_json="{}", retention="PERMANENT",
            )

        def fetch_comments(self, video_ref):
            return ()

    monkeypatch.setattr(cli, "BilibiliHttpAdapter", lambda settings, asr=None: Crawler())
    settings = _settings(tmp_path, bilibili_http_enabled=True,
                         bilibili_author_hmac_secret=SecretStr("x" * 32))

    result = cli._run_collection(settings, "BV1xx411c7mD", 5)

    assert set(result) == {
        "job_id", "case_id", "duplicate", "status", "transcript_source", "comment_count"
    }
    assert result["status"] == "SUCCESS"
    assert result["transcript_source"] == "NONE"
    assert result["comment_count"] == 0

