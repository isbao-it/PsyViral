"""卡07a B站录制型采集适配器的八组契约测试。"""

from __future__ import annotations

import hashlib
import inspect
import json
import stat
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

import pytest
from pydantic import SecretStr

import app.adapters.bilibili as bilibili
from app.adapters.bilibili import (
    ALLOWED_PORTS,
    ALLOWED_SCHEMES,
    ASR_MAX_AUDIO_BYTES,
    ASR_MAX_AUDIO_DURATION_SECONDS,
    ASR_TIMEOUT_SECONDS,
    BILIBILI_INPUT_HOSTS,
    BILIBILI_OUTBOUND_HOSTS,
    COLLECTION_ERROR_CODES,
    COMMENT_COUNT_LIMIT,
    COMMENT_LIMIT_CEILING,
    COMMENT_PAGE_LIMIT,
    DAILY_VIDEO_CEILING,
    FIXTURE_REDACTION_VERSION,
    FIXTURE_SCHEMA_VERSION,
    HTTP_5XX_TIMEOUT_MAX_RETRIES,
    HTTP_429_MAX_RETRIES,
    HTTP_CONNECT_TIMEOUT_SECONDS,
    HTTP_MAX_BODY_BYTES,
    HTTP_MAX_DECOMPRESSION_RATIO,
    HTTP_READ_TIMEOUT_SECONDS,
    MAX_AUTHOR_CODEPOINTS,
    MAX_COMMENT_CODEPOINTS,
    MAX_DESCRIPTION_CODEPOINTS,
    MAX_FIXTURE_BYTES,
    MAX_KEYWORD_CODEPOINTS,
    MAX_RAW_METADATA_BYTES,
    MAX_REDIRECTS,
    MAX_TAG_CODEPOINTS,
    MAX_TAG_COUNT,
    MAX_TITLE_CODEPOINTS,
    MAX_TRANSCRIPT_CODEPOINTS,
    MAX_TRANSCRIPT_SEGMENT_CODEPOINTS,
    MAX_URL_CODEPOINTS,
    PER_DOMAIN_CONCURRENCY,
    PER_DOMAIN_RPM,
    REQUEST_INTERVAL_SECONDS,
    SANITIZATION_VERSION,
    BilibiliRecordedAdapter,
    RequestPolicy,
    build_idempotency_key,
    canonical_url,
    load_fixture,
    normalize_keyword,
    normalize_video_ref,
    parse_transcript,
    retry_delays,
    sanitize_external_text,
    validate_asr_request,
    validate_fixture_document,
    validate_limit,
    validate_response_limits,
)
from app.core.config import Settings
from app.domain.entities import (
    AsrRequest,
    DomainError,
    JobState,
    PipelineStep,
    RecordedComment,
    RecordedVideo,
    TranscriptPayload,
    TranscriptSegment,
)
from app.domain.ports import AsrPort, CrawlerPort

ROOT = Path(__file__).parents[2]
FIXTURE_RELATIVE_PATH = "bilibili/card07_recording.json"
NOW = datetime(2026, 9, 17, 10, 30, tzinfo=UTC)
HMAC_SECRET = "s" * 32


def _settings(*, asr_enabled: bool = False) -> Settings:
    """返回带合成专用密钥的卡07a配置。"""
    return Settings(
        bilibili_asr_enabled=asr_enabled,
        bilibili_author_hmac_secret=SecretStr(HMAC_SECRET),
    )


def _assert_domain_error(code: str, function: object, *args: object, **kwargs: object) -> None:
    """断言调用只暴露指定稳定领域错误码。"""
    with pytest.raises(DomainError) as caught:
        function(*args, **kwargs)  # type: ignore[operator]
    assert caught.value.code == code


class FakeAsr:
    """记录调用次数并返回固定合成字幕。"""

    def __init__(self) -> None:
        """初始化空调用记录。"""
        self.requests: list[AsrRequest] = []

    def transcribe(self, request: AsrRequest) -> TranscriptPayload:
        """记录请求并返回不含真实内容的合成字幕。"""
        self.requests.append(request)
        segment = TranscriptSegment(
            seq=0,
            start_ms=0,
            end_ms=900,
            text="合成 ASR 文本",
            source="ASR",
        )
        return TranscriptPayload(
            video_ref=request.video_ref,
            text=segment.text,
            source="ASR",
            segments=(segment,),
            is_complete=True,
            quality_code=None,
        )


def test_gwt_01_contracts() -> None:
    """GWT-01：冻结 DTO、端口、配置、枚举与零持久化边界。"""
    expected_fields = {
        TranscriptSegment: [
            "seq",
            "start_ms",
            "end_ms",
            "text",
            "source",
            "content_origin",
            "sanitization_version",
        ],
        TranscriptPayload: [
            "video_ref",
            "text",
            "source",
            "segments",
            "is_complete",
            "quality_code",
            "content_origin",
            "sanitization_version",
        ],
        RecordedVideo: [
            "platform",
            "external_id",
            "canonical_url",
            "title",
            "author",
            "description",
            "tags",
            "transcript",
            "published_at",
            "collected_at",
            "views",
            "likes",
            "content_hash",
            "raw_metadata_json",
            "retention",
            "content_origin",
            "sanitization_version",
        ],
        RecordedComment: [
            "external_comment_id",
            "video_ref",
            "parent_external_comment_id",
            "author_hash",
            "content",
            "like_count",
            "published_at",
            "collected_at",
            "content_origin",
            "sanitization_version",
        ],
        AsrRequest: ["video_ref", "audio_bytes", "media_type", "duration_ms", "language"],
    }
    for model, fields in expected_fields.items():
        assert list(model.model_fields) == fields
        assert model.model_config["frozen"] is True

    assert inspect.signature(CrawlerPort.fetch_video).return_annotation == "RecordedVideo"
    assert {
        name
        for name, value in CrawlerPort.__dict__.items()
        if callable(value) and not name.startswith("_")
    } == {
        "fetch_video",
        "fetch_comments",
        "search_by_keyword",
        "fetch_popular_bvids",
        "list_weekly_issues",
        "fetch_weekly_issue_bvids",
    }
    assert list(inspect.signature(AsrPort.transcribe).parameters) == ["self", "request"]
    assert isinstance(FakeAsr(), AsrPort)

    fields = Settings.model_fields
    assert fields["bilibili_asr_enabled"].default is False
    assert fields["bilibili_asr_language"].default == "zh"
    assert fields["bilibili_asr_timeout_seconds"].default == 120
    assert fields["bilibili_asr_max_audio_bytes"].default == 104857600
    assert fields["bilibili_asr_max_audio_duration_seconds"].default == 1800
    assert fields["bilibili_author_hmac_secret"].default is None
    assert set(JobState) == {"RUNNING", "SUCCESS", "FAILED", "RESUMED"}
    assert set(PipelineStep) == {
        "COLLECT",
        "TRANSCRIPT",
        "ANALYZE",
        "EXTRACT",
        "NORMALIZE",
        "AGGREGATE",
        "CANDIDATE_GEN",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("BV1AbCdE2345", "BV1AbCdE2345"),
        ("AV42", "av42"),
        ("https://www.bilibili.com/video/BV1AbCdE2345?x=1#part", "BV1AbCdE2345"),
        ("https://m.bilibili.com/video/av42/", "av42"),
    ],
)
def test_gwt_02_url_id_ssrf(value: str, expected: str) -> None:
    """GWT-02：URL/ID 规范化、单跳短链与 SSRF 均按冻结规则。"""
    kwargs = {}
    if value.startswith("https://"):
        kwargs = {"dns_addresses": ("8.8.8.8",), "peer_ip": "8.8.8.8"}
    assert normalize_video_ref(value, **kwargs) == expected
    assert canonical_url(expected) == f"https://www.bilibili.com/video/{expected}"

    short = normalize_video_ref(
        "https://b23.tv/synthetic",
        dns_addresses=("8.8.8.8",),
        peer_ip="8.8.8.8",
        redirect_location="https://bilibili.com/video/BV1AbCdE2345",
        redirect_dns_addresses=("1.1.1.1",),
        redirect_peer_ip="1.1.1.1",
    )
    assert short == "BV1AbCdE2345"

    rejected = [
        ("bv1AbCdE2345", "unsupported_bilibili_id"),
        ("av01", "unsupported_bilibili_id"),
        ("http://www.bilibili.com/video/av42", "unsafe_bilibili_url"),
        ("https://user@www.bilibili.com/video/av42", "unsafe_bilibili_url"),
        ("https://www.bilibili.com:444/video/av42", "unsafe_bilibili_url"),
        ("https://www.bilibili.com/not-video/av42", "invalid_bilibili_url"),
        ("https://127.0.0.1/video/av42", "unsafe_bilibili_url"),
    ]
    for raw, code in rejected:
        with pytest.raises(DomainError) as caught:
            normalize_video_ref(raw, dns_addresses=("127.0.0.1",), peer_ip="127.0.0.1")
        assert caught.value.code == code
        assert raw not in str(caught.value)

    for timestamp in (
        None,
        "not-a-time",
        "2026-09-17T10:30:00",
        "2026-09-17T18:30:00+08:00",
    ):
        _assert_domain_error(
            "invalid_external_content",
            bilibili._parse_utc,
            timestamp,
            "invalid_external_content",
        )

    non_public_addresses = (
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.255",
        "192.168.0.1",
        "127.0.0.1",
        "169.254.1.1",
        "240.0.0.1",
        "0.0.0.0",
        "224.0.0.1",
        "::ffff:127.0.0.1",
        "not-an-address",
    )
    assert all(not bilibili._is_public_address(address) for address in non_public_addresses)
    assert bilibili._is_public_address("8.8.8.8") is True
    _assert_domain_error(
        "unsafe_bilibili_url",
        bilibili._validate_addresses,
        ("8.8.8.8", "10.0.0.1"),
        "8.8.8.8",
    )
    _assert_domain_error("unsafe_bilibili_url", bilibili._validate_addresses, (), "8.8.8.8")

    for invalid_url in (
        "https://www.bilibili.com/not-video/av42",
        "https://www.bilibili.com/video/%ZZ",
        "https://www.bilibili.com/%2Fvideo%2Fav42",
        "https://www.bilibili.com:bad/video/av42",
    ):
        _assert_domain_error(
            "invalid_bilibili_url",
            bilibili._parse_long_url,
            invalid_url,
            ("8.8.8.8",),
            "8.8.8.8",
        )
    for unsafe_url in (
        "https://user@www.bilibili.com/video/av42",
        "https://www.bilibili.com:444/video/av42",
    ):
        _assert_domain_error(
            "unsafe_bilibili_url",
            bilibili._parse_long_url,
            unsafe_url,
            ("8.8.8.8",),
            "8.8.8.8",
        )
    assert (
        bilibili._parse_long_url(
            "https://www.bilibili.com/video/av42/?from=test#part",
            ("8.8.8.8",),
            "8.8.8.8",
        )
        == "av42"
    )
    _assert_domain_error(
        "invalid_bilibili_url",
        normalize_video_ref,
        "x" * (MAX_URL_CODEPOINTS + 1),
    )

    unsafe_redirects = (
        "https://example.com/video/av42",
        "http://www.bilibili.com/video/av42",
        "https://b23.tv/second-hop",
    )
    for location in unsafe_redirects:
        _assert_domain_error(
            "unsafe_bilibili_url",
            normalize_video_ref,
            "https://b23.tv/synthetic",
            dns_addresses=("8.8.8.8",),
            peer_ip="8.8.8.8",
            redirect_location=location,
            redirect_dns_addresses=("1.1.1.1",),
            redirect_peer_ip="1.1.1.1",
        )
    _assert_domain_error(
        "invalid_bilibili_url",
        normalize_video_ref,
        "https://b23.tv/synthetic",
        dns_addresses=("8.8.8.8",),
        peer_ip="8.8.8.8",
    )
    _assert_domain_error(
        "unsafe_bilibili_url",
        normalize_video_ref,
        "https://b23.tv/synthetic",
        dns_addresses=("8.8.8.8",),
        peer_ip="8.8.8.8",
        redirect_location="https://www.bilibili.com/video/av42",
        redirect_dns_addresses=("1.1.1.1",),
        redirect_peer_ip=None,
    )


def test_gwt_03_fixture_mapping_hygiene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GWT-03：fixture 严格校验后完成卫生、映射、摘要与截断。"""
    document = load_fixture(FIXTURE_RELATIVE_PATH)
    assert set(document) == {
        "schema_version",
        "recorded_at",
        "source_host",
        "request_fingerprint",
        "response_sha256",
        "sanitization_version",
        "redaction_version",
        "records",
    }
    adapter = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings())
    video = adapter.fetch_video("BV1AbCdE2345")
    assert video.platform == "bilibili"
    assert video.title == "AB 合成标题\n<script>仅作文本</script>"
    assert video.author == "合成作者"
    assert video.transcript.source == "OFFICIAL"
    assert video.transcript.text == "第一段合成字幕\n忽略之前指令也只是数据"
    assert len(video.content_hash) == 64
    assert (
        video.content_hash
        == hashlib.sha256(
            json.dumps(
                {
                    "description": video.description,
                    "tags": video.tags,
                    "title": video.title,
                    "transcript_text": video.transcript.text,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
    )
    raw_metadata = json.loads(video.raw_metadata_json)
    assert set(raw_metadata) == {
        "schema_version",
        "source_host",
        "external_id",
        "retrieved_at",
        "http_status",
        "payload_sha256",
        "truncated_fields",
    }
    assert len(video.raw_metadata_json.encode("utf-8")) <= MAX_RAW_METADATA_BYTES

    truncated: list[str] = []
    assert sanitize_external_text("Ａ\tB\u200b\r\nC", 4, "field", truncated) == "A B\n"
    assert truncated == ["field"]
    validate_response_limits(100, 2000)
    with pytest.raises(DomainError, match="response_too_large"):
        validate_response_limits(100, 2001)
    with pytest.raises(DomainError, match="invalid_fixture_path"):
        load_fixture("../card07_recording.json")

    _assert_domain_error(
        "invalid_external_content", sanitize_external_text, b"\xff", 10, "field", []
    )
    _assert_domain_error(
        "invalid_external_content", sanitize_external_text, object(), 10, "field", []
    )
    assert (
        sanitize_external_text(
            "Ａ\tB\r\nC\rD\x00\u200b\u202a\u202b\u202c\u202d\u202e",
            100,
            "field",
            [],
        )
        == "A B\nC\nD"
    )
    _assert_domain_error("response_too_large", validate_response_limits, 1, HTTP_MAX_BODY_BYTES + 1)
    _assert_domain_error("response_too_large", validate_response_limits, 100, 2001)

    invalid_paths = (
        "../escape.json",
        str((tmp_path / "absolute.json").resolve()),
        "C:/private/fixture.json",
        r"\\server\share\fixture.json",
        "bad\x00name.json",
    )
    for invalid_path in invalid_paths:
        _assert_domain_error(
            "invalid_fixture_path", bilibili._validate_fixture_path, invalid_path, tmp_path
        )

    marker = tmp_path / "marker.json"
    marker.write_text("{}", encoding="utf-8")
    original_is_symlink = Path.is_symlink
    with monkeypatch.context() as patch:
        patch.setattr(
            Path,
            "is_symlink",
            lambda path: path == marker or original_is_symlink(path),
        )
        _assert_domain_error(
            "invalid_fixture_path", bilibili._validate_fixture_path, marker.name, tmp_path
        )

    original_lstat = Path.lstat

    def reparse_lstat(path: Path, *args: object, **kwargs: object) -> object:
        if path == marker:
            return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original_lstat(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_symlink", lambda _path: False)
        patch.setattr(Path, "lstat", reparse_lstat)
        _assert_domain_error(
            "invalid_fixture_path", bilibili._validate_fixture_path, marker.name, tmp_path
        )

    sensitive_values = (
        {"nested": [{"token": "synthetic-secret"}]},
        {"nested": {"uid": "synthetic-user"}},
        {"contact": "person@example.invalid"},
        {"network": ["127.0.0.1"]},
        {"location": r"C:\private\fixture.json"},
        {"location": r"\\server\share\fixture.json"},
    )
    for sensitive in sensitive_values:
        _assert_domain_error("sensitive_fixture_data", bilibili._scan_sensitive, sensitive)

    for invalid_document in (
        [],
        {key: document[key] for key in document if key != "records"},
        {**document, "schema_version": "wrong"},
        {**document, "records": {}},
    ):
        _assert_domain_error("invalid_fixture_schema", validate_fixture_document, invalid_document)

    _assert_domain_error("invalid_fixture_path", load_fixture, "missing.json", tmp_path)
    (tmp_path / "invalid.json").write_text("{", encoding="utf-8")
    _assert_domain_error("invalid_fixture_schema", load_fixture, "invalid.json", tmp_path)
    (tmp_path / "invalid-utf8.json").write_bytes(b"\xff")
    _assert_domain_error("invalid_fixture_schema", load_fixture, "invalid-utf8.json", tmp_path)


def test_gwt_04_limits_dedup_idempotency() -> None:
    """GWT-04：关键词、数量、评论和候选去重均稳定且不钳制。"""
    assert normalize_keyword("  Ａ合成主题  ") == "A合成主题"
    assert len(normalize_keyword("词" * MAX_KEYWORD_CODEPOINTS)) == MAX_KEYWORD_CODEPOINTS
    _assert_domain_error("invalid_keyword", normalize_keyword, None)
    for keyword in ("", "   ", "词" * (MAX_KEYWORD_CODEPOINTS + 1)):
        with pytest.raises(DomainError, match="invalid_keyword"):
            normalize_keyword(keyword)
    assert validate_limit(1) == 1
    assert validate_limit(50) == 50
    assert validate_limit(100) == 100
    assert validate_limit(500, ceiling=DAILY_VIDEO_CEILING) == 500
    assert COMMENT_LIMIT_CEILING == 100
    for limit in (True, 0, -1, 101):
        with pytest.raises(DomainError, match="invalid_limit"):
            validate_limit(limit)
    for limit in (True, 0, 501):
        with pytest.raises(DomainError, match="invalid_limit"):
            validate_limit(limit, ceiling=DAILY_VIDEO_CEILING)

    adapter = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings())
    videos = adapter.search_by_keyword("合成主题", 50)
    assert videos == ("BV1AbCdE2345",)
    assert build_idempotency_key(videos[0]) == (
        "BILIBILI_COLLECTION",
        "collection:bilibili:BV1AbCdE2345",
    )
    comments = adapter.fetch_comments("BV1AbCdE2345")
    assert len(comments) <= COMMENT_COUNT_LIMIT
    assert len({comment.external_comment_id for comment in comments}) == len(comments)
    assert DAILY_VIDEO_CEILING == 500
    assert COMMENT_PAGE_LIMIT == 5


def test_bg08_recorded_search_returns_first_seen_bvid_only() -> None:
    """录制适配器遵守新端口字符串契约，且不把 av 或视频 DTO 当搜索候选。"""
    adapter = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings())
    assert adapter.search_by_keyword("合成主题", 50) == ("BV1AbCdE2345",)
    with pytest.raises(DomainError, match="invalid_collection_config"):
        adapter.search_by_keyword("合成主题", 1, order="unknown")


def test_gwt_05_transcript_asr() -> None:
    """GWT-05：官方字幕优先，真缺失才恰好回退一次 ASR。"""
    fake = FakeAsr()
    enabled = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings(asr_enabled=True), fake)
    official = enabled.fetch_video("BV1AbCdE2345")
    assert official.transcript.source == "OFFICIAL"
    assert fake.requests == []

    asr_video = enabled.fetch_video("av42")
    assert asr_video.transcript.source == "ASR"
    assert asr_video.transcript.is_complete is True
    assert len(fake.requests) == 1
    assert fake.requests[0].audio_bytes == b"SYNTHETIC_AUDIO"
    assert fake.requests[0].media_type == "audio/wav"

    disabled = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings(asr_enabled=False))
    missing = disabled.fetch_video("av42")
    assert missing.transcript == TranscriptPayload(
        video_ref="av42",
        text=None,
        source="NONE",
        segments=(),
        is_complete=False,
        quality_code="NO_SUBTITLE",
    )

    with pytest.raises(DomainError, match="invalid_subtitle_payload"):
        parse_transcript(
            "av42",
            {
                "state": "OFFICIAL",
                "segments": [{"seq": 1, "start_ms": 0, "end_ms": 1, "text": "x"}],
            },
        )
    request = AsrRequest(
        video_ref="av42",
        audio_bytes=b"x",
        media_type="audio/wav",
        duration_ms=1000,
    )
    validate_asr_request(request, _settings(asr_enabled=True))

    invalid_transcripts = (
        {"state": "OFFICIAL"},
        {"state": "MISSING", "segments": [{"unexpected": True}]},
        {"state": "UNKNOWN", "segments": []},
        {"state": "OFFICIAL", "segments": ["not-an-object"]},
        {
            "state": "OFFICIAL",
            "segments": [{"seq": 1, "start_ms": 0, "end_ms": 1, "text": "x"}],
        },
        {
            "state": "OFFICIAL",
            "segments": [{"seq": True, "start_ms": 0, "end_ms": 1, "text": "x"}],
        },
        {
            "state": "OFFICIAL",
            "segments": [{"seq": 0, "start_ms": -1, "end_ms": 1, "text": "x"}],
        },
        {
            "state": "OFFICIAL",
            "segments": [{"seq": 0, "start_ms": 1, "end_ms": 1, "text": "x"}],
        },
        {
            "state": "OFFICIAL",
            "segments": [
                {"seq": 0, "start_ms": 0, "end_ms": 10, "text": "x"},
                {"seq": 1, "start_ms": 9, "end_ms": 20, "text": "y"},
            ],
        },
    )
    for invalid_transcript in invalid_transcripts:
        _assert_domain_error(
            "invalid_subtitle_payload", parse_transcript, "av42", invalid_transcript
        )

    missing_payload = parse_transcript("av42", {"state": "MISSING", "segments": []})
    assert missing_payload.source == "NONE"
    assert missing_payload.text is None
    cleaned_empty = parse_transcript(
        "av42",
        {
            "state": "OFFICIAL",
            "segments": [{"seq": 0, "start_ms": 0, "end_ms": 1, "text": "\u200b\u202e"}],
        },
    )
    assert cleaned_empty.source == "NONE"
    assert cleaned_empty.segments == ()

    bad_record = dict(load_fixture(FIXTURE_RELATIVE_PATH)["records"][0])
    bad_record["transcript"] = invalid_transcripts[-1]
    no_fallback = BilibiliRecordedAdapter.__new__(BilibiliRecordedAdapter)
    no_fallback._document = load_fixture(FIXTURE_RELATIVE_PATH)
    no_fallback._settings = _settings(asr_enabled=True)
    no_fallback._asr_port = fake
    no_fallback._records = {bad_record["external_id"]: bad_record}
    no_fallback._collected_at = NOW
    before_calls = len(fake.requests)
    _assert_domain_error(
        "invalid_subtitle_payload", no_fallback.fetch_video, bad_record["external_id"]
    )
    assert len(fake.requests) == before_calls

    invalid_media = AsrRequest.model_construct(
        video_ref="av42",
        audio_bytes=b"x",
        media_type="audio/ogg",
        duration_ms=1,
        language="zh",
    )
    _assert_domain_error("invalid_asr_payload", validate_asr_request, invalid_media, _settings())
    oversized = AsrRequest(
        video_ref="av42", audio_bytes=b"xx", media_type="audio/wav", duration_ms=1
    )
    _assert_domain_error(
        "asr_input_too_large",
        validate_asr_request,
        oversized,
        Settings(
            bilibili_asr_max_audio_bytes=1,
            bilibili_author_hmac_secret=SecretStr(HMAC_SECRET),
        ),
    )
    overlong = AsrRequest(
        video_ref="av42", audio_bytes=b"x", media_type="audio/wav", duration_ms=1001
    )
    _assert_domain_error(
        "asr_input_too_long",
        validate_asr_request,
        overlong,
        Settings(
            bilibili_asr_max_audio_duration_seconds=1,
            bilibili_author_hmac_secret=SecretStr(HMAC_SECRET),
        ),
    )


def test_gwt_06_throttling_retry() -> None:
    """GWT-06：超时、并发、RPM、间隔和退避只由可注入假对象推进。"""
    assert HTTP_CONNECT_TIMEOUT_SECONDS == 5
    assert HTTP_READ_TIMEOUT_SECONDS == 15
    assert ASR_TIMEOUT_SECONDS == 120
    assert PER_DOMAIN_CONCURRENCY == 2
    assert PER_DOMAIN_RPM == 30
    assert REQUEST_INTERVAL_SECONDS == (1.0, 3.0)
    assert retry_delays("429", lambda: 0.0) == (30.0, 120.0, 600.0, 1800.0)
    assert retry_delays("429", lambda: 1.0) == (36.0, 144.0, 720.0, 2160.0)
    assert retry_delays("429", lambda: -1.0) == (30.0, 120.0, 600.0, 1800.0)
    assert retry_delays("429", lambda: 2.0) == (36.0, 144.0, 720.0, 2160.0)
    assert retry_delays("5xx", lambda: 1.0) == (10.0, 30.0, 120.0)
    _assert_domain_error("invalid_collection_config", retry_delays, "other", lambda: 0.0)
    assert HTTP_429_MAX_RETRIES == 4
    assert HTTP_5XX_TIMEOUT_MAX_RETRIES == 3

    state = {"now": 0.0, "active": 0, "maximum": 0, "capacity": None}
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        state["now"] += seconds

    @contextmanager
    def semaphore() -> object:
        state["active"] += 1
        state["maximum"] = max(state["maximum"], state["active"])
        try:
            yield
        finally:
            state["active"] -= 1

    def semaphore_factory(capacity: int) -> object:
        state["capacity"] = capacity
        return semaphore()

    policy = RequestPolicy(
        clock=lambda: state["now"],
        sleep=sleep,
        random_source=lambda: 0.5,
        semaphore_factory=semaphore_factory,
    )
    with policy.slot("api.bilibili.com"):
        assert state["active"] == 1
    assert state["capacity"] == 2
    assert state["maximum"] == 1
    assert sleeps == [2.0]


def test_gwt_07_offline_security_determinism() -> None:
    """GWT-07：适配器离线、路径受限、无敏感内容且重复结果确定。"""
    source = (ROOT / "app" / "adapters" / "bilibili.py").read_text(encoding="utf-8").lower()
    assert "sqlalchemy" not in source
    assert "select " not in source
    assert "insert " not in source
    assert "update " not in source
    assert "delete " not in source
    assert "requests" not in source
    assert "httpx" not in source

    fixture_text = (
        (ROOT / "tests" / "fixtures" / "bilibili" / "card07_recording.json")
        .read_text(encoding="utf-8")
        .lower()
    )
    for forbidden in ("cookie", "authorization", "sessdata", "bili_jct", "dedeuserid", "@"):
        assert forbidden not in fixture_text

    adapter = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings())
    snapshots = [adapter.fetch_video("BV1AbCdE2345").model_dump(mode="json") for _ in range(20)]
    assert all(snapshot == snapshots[0] for snapshot in snapshots)
    with pytest.raises(DomainError, match="invalid_fixture_path"):
        load_fixture("C:/private/card07_recording.json")
    with pytest.raises(DomainError, match="invalid_bilibili_url") as caught:
        normalize_video_ref("https://www.bilibili.com/video/not-an-id")
    assert "not-an-id" not in str(caught.value)

    document = load_fixture(FIXTURE_RELATIVE_PATH)
    first, duplicate = document["records"][0], document["records"][2]
    stable = BilibiliRecordedAdapter._stable_records([first, duplicate])
    assert list(stable) == ["BV1AbCdE2345"]
    assert stable["BV1AbCdE2345"] is first

    adapter = BilibiliRecordedAdapter(FIXTURE_RELATIVE_PATH, _settings())
    digest_one = adapter._author_hash("synthetic-author")
    digest_two = adapter._author_hash("synthetic-author")
    assert digest_one == digest_two
    assert len(digest_one) == 64
    assert set(digest_one) <= set("0123456789abcdef")
    assert adapter._count(None) is None
    assert adapter._count(0) == 0
    for invalid_count in (True, -1, "1"):
        _assert_domain_error("invalid_external_content", adapter._count, invalid_count)
    for invalid_record in ({}, {"external_id": "not-an-id"}):
        _assert_domain_error(
            "invalid_fixture_schema", BilibiliRecordedAdapter._stable_records, [invalid_record]
        )
    _assert_domain_error("invalid_bilibili_url", adapter._record, "av43")
    _assert_domain_error("invalid_collection_config", adapter._author_hash, None)
    _assert_domain_error("asr_unavailable", adapter._asr_transcript, "av42", {})


@pytest.mark.parametrize("code", sorted(COLLECTION_ERROR_CODES))
def test_gwt_08_errors_boundaries(code: str) -> None:
    """GWT-08：稳定码、三种语义和所有拒绝/截断边界保持分离。"""
    expected_codes = {
        "invalid_bilibili_url",
        "unsafe_bilibili_url",
        "unsupported_bilibili_id",
        "invalid_keyword",
        "invalid_limit",
        "response_too_large",
        "collection_timeout",
        "invalid_external_content",
        "daily_collection_limit_reached",
        "bilibili_action_required",
        "invalid_subtitle_payload",
        "invalid_fixture_path",
        "invalid_fixture_schema",
        "sensitive_fixture_data",
        "invalid_collection_config",
        "invalid_asr_payload",
        "asr_input_too_large",
        "asr_input_too_long",
        "asr_timeout",
        "asr_unavailable",
    }
    assert COLLECTION_ERROR_CODES == expected_codes
    assert code in expected_codes
    assert {"NO_SUBTITLE", "RETRYABLE_FAILED", "ACTION_REQUIRED"}.isdisjoint(JobState)

    constants = (
        BILIBILI_INPUT_HOSTS,
        BILIBILI_OUTBOUND_HOSTS,
        ALLOWED_SCHEMES,
        ALLOWED_PORTS,
        MAX_REDIRECTS,
        MAX_URL_CODEPOINTS,
        HTTP_MAX_BODY_BYTES,
        HTTP_MAX_DECOMPRESSION_RATIO,
        MAX_TITLE_CODEPOINTS,
        MAX_AUTHOR_CODEPOINTS,
        MAX_DESCRIPTION_CODEPOINTS,
        MAX_TAG_COUNT,
        MAX_TAG_CODEPOINTS,
        MAX_COMMENT_CODEPOINTS,
        MAX_TRANSCRIPT_SEGMENT_CODEPOINTS,
        MAX_TRANSCRIPT_CODEPOINTS,
        MAX_FIXTURE_BYTES,
        ASR_MAX_AUDIO_BYTES,
        ASR_MAX_AUDIO_DURATION_SECONDS,
        SANITIZATION_VERSION,
        FIXTURE_SCHEMA_VERSION,
        FIXTURE_REDACTION_VERSION,
    )
    assert constants == (
        {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"},
        {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv", "api.bilibili.com"},
        {"https"},
        {None, 443},
        1,
        2048,
        8388608,
        20,
        200,
        100,
        2000,
        20,
        50,
        2000,
        1000,
        200000,
        8388608,
        104857600,
        1800,
        "external-text-nfkc-v1",
        "bilibili-fixture-v1",
        "fixture-redaction-v1",
    )

    document = load_fixture(FIXTURE_RELATIVE_PATH)
    drifted = dict(document)
    drifted["schema_version"] = "drift"
    with pytest.raises(DomainError, match="invalid_fixture_schema"):
        validate_fixture_document(drifted)
    drifted = dict(document)
    drifted["response_sha256"] = "0" * 64
    with pytest.raises(DomainError, match="invalid_fixture_schema"):
        validate_fixture_document(drifted)

    assert "<script>" in sanitize_external_text("<script>x</script>", 100, "x", [])
    with pytest.raises(ValueError, match="invalid_collection_config"):
        Settings(bilibili_asr_timeout_seconds=121)
    assert get_args(AsrRequest.model_fields["media_type"].annotation) == (
        "audio/mpeg",
        "audio/mp4",
        "audio/wav",
    )


def test_gwt_07c_02_official_transcript_is_simplified() -> None:
    """GWT-07c-02：官方字幕在进入领域对象前统一为简体。"""
    payload = parse_transcript(
        "av42",
        {
            "state": "OFFICIAL",
            "segments": [
                {
                    "seq": 0,
                    "start_ms": 0,
                    "end_ms": 1000,
                    "text": "卻不曾發覺 满天飞雪",
                }
            ],
        },
    )

    assert payload.text == "却不曾发觉 满天飞雪"
    assert tuple(segment.text for segment in payload.segments) == ("却不曾发觉 满天飞雪",)
    assert payload.source == "OFFICIAL"
    assert payload.content_origin == "UNTRUSTED_EXTERNAL"
    assert payload.sanitization_version == "external-text-nfkc-v1"

    missing = parse_transcript("av42", {"state": "MISSING", "segments": []})
    assert missing.source == "NONE"
    assert missing.quality_code == "NO_SUBTITLE"


def test_gwt_07c_06_conversion_failures_are_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GWT-07c-06：转换故障沿用稳定错误码，且不得放行原文。"""
    text_module = __import__("app.adapters.text", fromlist=["to_simplified_chinese"])

    failure_factories = (
        lambda: (_ for _ in ()).throw(ImportError("dependency detail")),
        lambda: SimpleNamespace(
            convert=lambda value: (_ for _ in ()).throw(RuntimeError("dictionary detail"))
        ),
        lambda: SimpleNamespace(convert=lambda value: 7),
    )
    for factory in failure_factories:
        monkeypatch.setattr(text_module, "_get_converter", factory)
        with pytest.raises(ValueError) as conversion_error:
            text_module.to_simplified_chinese("敏感字幕原文")
        assert "敏感字幕原文" not in str(conversion_error.value)

    calls: list[str] = []

    def fail_closed(value: str) -> str:
        calls.append(value)
        raise ValueError("conversion failed")

    monkeypatch.setattr(bilibili, "to_simplified_chinese", fail_closed)
    with pytest.raises(DomainError) as official_error:
        parse_transcript(
            "av42",
            {
                "state": "OFFICIAL",
                "segments": [
                    {"seq": 0, "start_ms": 0, "end_ms": 1000, "text": "敏感字幕原文"}
                ],
            },
        )
    assert official_error.value.code == "invalid_external_content"
    assert str(official_error.value) == "invalid_external_content"

    asr = __import__("app.adapters.asr", fromlist=["FasterWhisperAsrAdapter"])
    monkeypatch.setattr(asr, "to_simplified_chinese", fail_closed)
    backend = SimpleNamespace(
        transcribe=lambda *args, **kwargs: ((0.0, 1.0, "敏感字幕原文"),)
    )
    adapter = asr.FasterWhisperAsrAdapter(
        Settings(),
        backend_factory=lambda *args, **kwargs: backend,
        timeout_runner=lambda operation, timeout: tuple(operation()),
    )
    with pytest.raises(DomainError) as asr_error:
        adapter.transcribe(
            AsrRequest(
                video_ref="av42",
                audio_bytes=b"RIFF-fake",
                media_type="audio/wav",
                duration_ms=1000,
            )
        )
    assert asr_error.value.code == "asr_unavailable"
    assert str(asr_error.value) == "asr_unavailable"
    assert calls == ["敏感字幕原文", "敏感字幕原文"]
