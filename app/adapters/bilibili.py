"""卡07a B站离线录制适配器、输入安全边界与 ASR 回退编排。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import stat
import unicodedata
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import unquote, urlsplit

from app.adapters.text import to_simplified_chinese
from app.core.config import Settings
from app.domain.entities import (
    AsrRequest,
    DomainError,
    RecordedComment,
    RecordedVideo,
    TranscriptPayload,
    TranscriptSegment,
)
from app.domain.ports import AsrPort, CrawlerPort

BILIBILI_INPUT_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"}
BILIBILI_OUTBOUND_HOSTS = BILIBILI_INPUT_HOSTS | {"api.bilibili.com"}
ALLOWED_SCHEMES = {"https"}
ALLOWED_PORTS = {None, 443}
MAX_REDIRECTS = 1  # 卡07安全契约：短链只准单跳，调高会形成开放重定向面。
MAX_URL_CODEPOINTS = 2048
MAX_KEYWORD_CODEPOINTS = 100
HTTP_MAX_BODY_BYTES = 8388608
HTTP_MAX_DECOMPRESSION_RATIO = 20
HTTP_CONNECT_TIMEOUT_SECONDS = 5
HTTP_READ_TIMEOUT_SECONDS = 15
PER_DOMAIN_CONCURRENCY = 2
PER_DOMAIN_RPM = 30
DAILY_VIDEO_CEILING = 500  # 卡19用户拍板：可配置日新增数的硬上限；放宽会扩大平台请求量。
COMMENT_LIMIT_CEILING = 100  # 卡07评论不超过100条；调高会扩大每视频抓取量。
COMMENT_PAGE_LIMIT = 5
COMMENT_COUNT_LIMIT = 100
REQUEST_INTERVAL_SECONDS = (1.0, 3.0)
HTTP_429_MAX_RETRIES = 4
HTTP_5XX_TIMEOUT_MAX_RETRIES = 3
MAX_TITLE_CODEPOINTS = 200
MAX_AUTHOR_CODEPOINTS = 100
MAX_DESCRIPTION_CODEPOINTS = 2000
MAX_TAG_COUNT = 20
MAX_TAG_CODEPOINTS = 50
MAX_COMMENT_CODEPOINTS = 2000
MAX_TRANSCRIPT_SEGMENT_CODEPOINTS = 1000
MAX_TRANSCRIPT_CODEPOINTS = 200000
MAX_RAW_METADATA_BYTES = 65536
MAX_FIXTURE_BYTES = 8388608
ASR_MAX_AUDIO_BYTES = 104857600
ASR_MAX_AUDIO_DURATION_SECONDS = 1800
ASR_TIMEOUT_SECONDS = 120
SANITIZATION_VERSION = "external-text-nfkc-v1"
FIXTURE_SCHEMA_VERSION = "bilibili-fixture-v1"
FIXTURE_REDACTION_VERSION = "fixture-redaction-v1"

COLLECTION_ERROR_CODES = {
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

_BV_PATTERN = re.compile(r"BV1[0-9A-Za-z]{9}\Z", re.ASCII)
_AV_PATTERN = re.compile(r"(?i:av)([1-9][0-9]{0,18})\Z", re.ASCII)
_HEX_PATTERN = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_FIXTURE_KEYS = {
    "schema_version",
    "recorded_at",
    "source_host",
    "request_fingerprint",
    "response_sha256",
    "sanitization_version",
    "redaction_version",
    "records",
}
_SENSITIVE_KEYS = {
    "cookie",
    "authorization",
    "token",
    "api_key",
    "sessdata",
    "bili_jct",
    "dedeuserid",
    "access_key",
    "refresh_token",
    "buvid",
    "device_id",
    "uid",
    "mid",
    "user_id",
    "phone",
    "email",
    "ip",
    "path",
}
_FIXTURE_ROOT = Path(__file__).parents[2] / "tests" / "fixtures"


def _canonical_json(value: object) -> str:
    """返回 hash 和证据摘要共用的规范 JSON。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _parse_utc(value: object, error_code: str) -> datetime:
    """把 ISO 文本解析成严格 UTC 时间，失败时只暴露稳定错误码。"""
    if not isinstance(value, str):
        raise DomainError(error_code)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise DomainError(error_code) from None
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise DomainError(error_code)
    return parsed


def _normalize_platform_id(value: str) -> str:
    """规范合法 BV/av 标识，不猜测或互换两种编号。"""
    if _BV_PATTERN.fullmatch(value):
        return value
    match = _AV_PATTERN.fullmatch(value)
    if match:
        return f"av{match.group(1)}"
    raise DomainError("unsupported_bilibili_id")


def _is_public_address(value: str) -> bool:
    """判断地址是否为公网单播，并额外检查 IPv4-mapped 地址。"""
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_global and not address.is_multicast and (mapped is None or mapped.is_global)


def _validate_addresses(addresses: Sequence[str], peer_ip: str | None) -> None:
    """要求 DNS 全部结果和连接对端都为公网单播地址。"""
    if not addresses or peer_ip is None:
        raise DomainError("unsafe_bilibili_url")
    if any(not _is_public_address(value) for value in (*addresses, peer_ip)):
        raise DomainError("unsafe_bilibili_url")


def _parse_long_url(value: str, dns_addresses: Sequence[str], peer_ip: str | None) -> str:
    """校验长链的全部结构和网络地址后返回平台 ID。"""
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise DomainError("invalid_bilibili_url") from None
    host = parsed.hostname.lower() if parsed.hostname else None
    if parsed.scheme.lower() not in ALLOWED_SCHEMES or host not in BILIBILI_INPUT_HOSTS:
        raise DomainError("unsafe_bilibili_url")
    if parsed.username is not None or parsed.password is not None or port not in ALLOWED_PORTS:
        raise DomainError("unsafe_bilibili_url")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise DomainError("unsafe_bilibili_url")
    path = unquote(parsed.path)
    parts = path.split("/")
    if (
        len(parts) not in {3, 4}
        or parts[0]
        or parts[1] != "video"
        or (len(parts) == 4 and parts[3])
    ):
        raise DomainError("invalid_bilibili_url")
    try:
        external_id = _normalize_platform_id(parts[2])
    except DomainError:
        raise DomainError("invalid_bilibili_url") from None
    _validate_addresses(dns_addresses, peer_ip)
    return external_id


def normalize_video_ref(
    value: str,
    *,
    dns_addresses: Sequence[str] = (),
    peer_ip: str | None = None,
    redirect_location: str | None = None,
    redirect_dns_addresses: Sequence[str] = (),
    redirect_peer_ip: str | None = None,
) -> str:
    """把合法 BV/av 或经安全校验的 URL 规范成稳定平台 ID。"""
    if not isinstance(value, str) or not value or len(value) > MAX_URL_CODEPOINTS:
        raise DomainError("invalid_bilibili_url")
    if "://" not in value:
        return _normalize_platform_id(value)
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise DomainError("invalid_bilibili_url") from None
    host = parsed.hostname.lower() if parsed.hostname else None
    if parsed.scheme.lower() not in ALLOWED_SCHEMES or host not in BILIBILI_INPUT_HOSTS:
        raise DomainError("unsafe_bilibili_url")
    if parsed.username is not None or parsed.password is not None or port not in ALLOWED_PORTS:
        raise DomainError("unsafe_bilibili_url")
    if host != "b23.tv":
        if redirect_location is not None:
            raise DomainError("unsafe_bilibili_url")
        return _parse_long_url(value, dns_addresses, peer_ip)
    _validate_addresses(dns_addresses, peer_ip)
    if redirect_location is None:
        raise DomainError("invalid_bilibili_url")
    target = urlsplit(redirect_location)
    if target.hostname is None or target.hostname.lower() == "b23.tv":
        raise DomainError("unsafe_bilibili_url")
    return _parse_long_url(redirect_location, redirect_dns_addresses, redirect_peer_ip)


def canonical_url(external_id: str) -> str:
    """返回不含尾斜杠、查询或 fragment 的规范视频地址。"""
    normalized = _normalize_platform_id(external_id)
    return f"https://www.bilibili.com/video/{normalized}"


def normalize_keyword(value: str) -> str:
    """清洗关键词并拒绝空值或超过100 code points 的输入。"""
    if not isinstance(value, str):
        raise DomainError("invalid_keyword")
    normalized = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(normalized) <= MAX_KEYWORD_CODEPOINTS:
        raise DomainError("invalid_keyword")
    return normalized


def validate_limit(value: int, *, ceiling: int = COMMENT_LIMIT_CEILING) -> int:
    """验证数量处于1到指定上界，拒绝布尔值。

    Args:
        value: 请求数量。
        ceiling: 调用点的上界，默认沿用卡07评论上限100。

    Returns:
        已验证的请求数量。
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not 1 <= value <= ceiling
    ):
        raise DomainError("invalid_limit")
    return value


def build_idempotency_key(external_id: str) -> tuple[str, str]:
    """返回手动采集的固定任务类型与视频级幂等键。"""
    normalized = _normalize_platform_id(external_id)
    return "BILIBILI_COLLECTION", f"collection:bilibili:{normalized}"


def _normalize_external_text(value: str | bytes) -> str:
    """执行既有 external-text-nfkc-v1 的类型与字符清洗。"""
    if isinstance(value, bytes):
        try:
            text = value.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise DomainError("invalid_external_content") from None
    elif isinstance(value, str):
        text = value
    else:
        raise DomainError("invalid_external_content")
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = text.replace("\t", " ")
    text = "".join(
        character
        for character in text
        if character == "\n" or unicodedata.category(character) not in {"Cc", "Cf"}
    ).strip()
    return text


def _truncate_external_text(
    text: str, limit: int, field_name: str, truncated_fields: list[str]
) -> str:
    """在全部规范化完成后执行稳定前缀截断并记录字段。"""
    if len(text) > limit:
        text = text[:limit]
        if field_name not in truncated_fields:
            truncated_fields.append(field_name)
    return text


def sanitize_external_text(
    value: str | bytes, limit: int, field_name: str, truncated_fields: list[str]
) -> str:
    """按 external-text-nfkc-v1 顺序清洗并按 code point 截断文本。"""
    return _truncate_external_text(
        _normalize_external_text(value), limit, field_name, truncated_fields
    )


def _sanitize_transcript_text(
    value: str | bytes, limit: int, field_name: str, truncated_fields: list[str]
) -> str:
    """先完成既有清洗和繁转简，再按原阈值截断字幕。"""
    text = _normalize_external_text(value)
    try:
        text = to_simplified_chinese(text)
    except ValueError:
        raise DomainError("invalid_external_content") from None
    return _truncate_external_text(text, limit, field_name, truncated_fields)


def validate_response_limits(compressed_size: int, decompressed_size: int) -> None:
    """在解析前拒绝解压后超8MiB或展开比超过20:1的响应。"""
    if compressed_size < 0 or decompressed_size < 0 or decompressed_size > HTTP_MAX_BODY_BYTES:
        raise DomainError("response_too_large")
    if decompressed_size and (
        compressed_size == 0 or decompressed_size / compressed_size > HTTP_MAX_DECOMPRESSION_RATIO
    ):
        raise DomainError("response_too_large")


def _validate_fixture_path(relative_path: str, fixture_root: Path) -> Path:
    """在读文件前拒绝绝对、穿越、符号链接和 reparse 路径。"""
    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise DomainError("invalid_fixture_path")
    candidate_path = Path(relative_path)
    windows_path = PureWindowsPath(relative_path)
    if candidate_path.is_absolute() or windows_path.is_absolute() or windows_path.drive:
        raise DomainError("invalid_fixture_path")
    if ".." in candidate_path.parts:
        raise DomainError("invalid_fixture_path")
    root = fixture_root.resolve()
    candidate = root.joinpath(candidate_path)
    current = root
    for part in candidate_path.parts:
        current = current / part
        if current.exists():
            details = current.lstat()
            attributes = getattr(details, "st_file_attributes", 0)
            if current.is_symlink() or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise DomainError("invalid_fixture_path")
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise DomainError("invalid_fixture_path") from None
    return resolved


def _scan_sensitive(value: object) -> None:
    """递归拒绝凭证、身份、联系方式、IP 与真实路径痕迹。"""
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).casefold() in _SENSITIVE_KEYS:
                raise DomainError("sensitive_fixture_data")
            _scan_sensitive(nested)
    elif isinstance(value, list):
        for nested in value:
            _scan_sensitive(nested)
    elif isinstance(value, str):
        if "@" in value or re.search(r"[A-Za-z]:[\\/]", value) or value.startswith("\\\\"):
            raise DomainError("sensitive_fixture_data")
        try:
            ipaddress.ip_address(value)
        except ValueError:
            return
        raise DomainError("sensitive_fixture_data")


def validate_fixture_document(document: object) -> dict[str, Any]:
    """验证 fixture 严格头、UTC、脱敏与 records 规范摘要。"""
    if not isinstance(document, dict) or set(document) != _FIXTURE_KEYS:
        raise DomainError("invalid_fixture_schema")
    if (
        document.get("schema_version") != FIXTURE_SCHEMA_VERSION
        or document.get("sanitization_version") != SANITIZATION_VERSION
        or document.get("redaction_version") != FIXTURE_REDACTION_VERSION
        or document.get("source_host") not in BILIBILI_OUTBOUND_HOSTS
        or not isinstance(document.get("records"), list)
    ):
        raise DomainError("invalid_fixture_schema")
    _parse_utc(document.get("recorded_at"), "invalid_fixture_schema")
    for hash_name in ("request_fingerprint", "response_sha256"):
        value = document.get(hash_name)
        if not isinstance(value, str) or _HEX_PATTERN.fullmatch(value) is None:
            raise DomainError("invalid_fixture_schema")
    expected_hash = hashlib.sha256(_canonical_json(document["records"]).encode("utf-8")).hexdigest()
    if not hmac.compare_digest(document["response_sha256"], expected_hash):
        raise DomainError("invalid_fixture_schema")
    _scan_sensitive(document)
    return document


def load_fixture(relative_path: str, fixture_root: Path = _FIXTURE_ROOT) -> dict[str, Any]:
    """从 tests/fixtures 内加载不超过8MiB且严格脱敏的录制文件。"""
    path = _validate_fixture_path(relative_path, fixture_root)
    try:
        if path.stat().st_size > MAX_FIXTURE_BYTES:
            raise DomainError("invalid_fixture_schema")
        raw = path.read_bytes()
    except OSError:
        raise DomainError("invalid_fixture_path") from None
    try:
        document = json.loads(raw.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise DomainError("invalid_fixture_schema") from None
    return validate_fixture_document(document)


def parse_transcript(
    video_ref: str, payload: object, truncated_fields: list[str] | None = None
) -> TranscriptPayload:
    """区分真缺失与坏字幕，并把官方片段清洗成连续结果。"""
    truncated = [] if truncated_fields is None else truncated_fields
    if not isinstance(payload, dict) or set(payload) != {"state", "segments"}:
        raise DomainError("invalid_subtitle_payload")
    state = payload.get("state")
    raw_segments = payload.get("segments")
    if not isinstance(raw_segments, list):
        raise DomainError("invalid_subtitle_payload")
    if state == "MISSING":
        if raw_segments:
            raise DomainError("invalid_subtitle_payload")
        return TranscriptPayload(
            video_ref=video_ref,
            text=None,
            source="NONE",
            segments=(),
            is_complete=False,
            quality_code="NO_SUBTITLE",
        )
    if state != "OFFICIAL":
        raise DomainError("invalid_subtitle_payload")

    parsed_segments: list[TranscriptSegment] = []
    previous_end = 0
    remaining = MAX_TRANSCRIPT_CODEPOINTS
    for expected_seq, raw_segment in enumerate(raw_segments):
        if not isinstance(raw_segment, dict) or set(raw_segment) != {
            "seq",
            "start_ms",
            "end_ms",
            "text",
        }:
            raise DomainError("invalid_subtitle_payload")
        seq = raw_segment["seq"]
        start_ms = raw_segment["start_ms"]
        end_ms = raw_segment["end_ms"]
        if (
            isinstance(seq, bool)
            or isinstance(start_ms, bool)
            or isinstance(end_ms, bool)
            or not all(isinstance(number, int) for number in (seq, start_ms, end_ms))
            or seq != expected_seq
            or start_ms < 0
            or end_ms <= start_ms
            or start_ms < previous_end
        ):
            raise DomainError("invalid_subtitle_payload")
        text = _sanitize_transcript_text(
            raw_segment["text"],
            MAX_TRANSCRIPT_SEGMENT_CODEPOINTS,
            f"transcript.segments[{seq}].text",
            truncated,
        )
        previous_end = end_ms
        if not text:
            continue
        if remaining <= 0:
            if "transcript.text" not in truncated:
                truncated.append("transcript.text")
            continue
        if len(text) > remaining:
            text = text[:remaining]
            if "transcript.text" not in truncated:
                truncated.append("transcript.text")
        parsed_segments.append(
            TranscriptSegment(
                seq=len(parsed_segments),
                start_ms=start_ms,
                end_ms=end_ms,
                text=text,
                source="OFFICIAL",
            )
        )
        remaining -= len(text)
    if not parsed_segments:
        return TranscriptPayload(
            video_ref=video_ref,
            text=None,
            source="NONE",
            segments=(),
            is_complete=False,
            quality_code="NO_SUBTITLE",
        )
    text = "\n".join(segment.text for segment in parsed_segments)
    return TranscriptPayload(
        video_ref=video_ref,
        text=text,
        source="OFFICIAL",
        segments=tuple(parsed_segments),
        is_complete=True,
        quality_code=None,
    )


def validate_asr_request(request: AsrRequest, settings: Settings) -> None:
    """在调用 ASR 前验证媒体类型、字节数、时长和冻结语言。"""
    if (
        request.media_type not in {"audio/mpeg", "audio/mp4", "audio/wav"}
        or request.language != "zh"
    ):
        raise DomainError("invalid_asr_payload")
    byte_limit = min(settings.bilibili_asr_max_audio_bytes, ASR_MAX_AUDIO_BYTES)
    duration_limit = min(
        settings.bilibili_asr_max_audio_duration_seconds,
        ASR_MAX_AUDIO_DURATION_SECONDS,
    )
    if len(request.audio_bytes) > byte_limit:
        raise DomainError("asr_input_too_large")
    if request.duration_ms > duration_limit * 1000:
        raise DomainError("asr_input_too_long")


def retry_delays(kind: str, random_source: Callable[[], float]) -> tuple[float, ...]:
    """按冻结序列返回429抖动或5xx/超时退避秒数。"""
    if kind == "429":
        return tuple(
            base * (1 + 0.2 * min(1.0, max(0.0, random_source()))) for base in (30, 120, 600, 1800)
        )
    if kind == "5xx":
        return (10.0, 30.0, 120.0)
    raise DomainError("invalid_collection_config")


class RequestPolicy:
    """用注入时钟、休眠、随机源和 semaphore 承载确定性请求节流。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        random_source: Callable[[], float],
        semaphore_factory: Callable[[int], AbstractContextManager[object]],
    ) -> None:
        """建立每域60秒窗口和固定容量 semaphore，不触发真实等待。"""
        self._clock = clock
        self._sleep = sleep
        self._random_source = random_source
        self._semaphore = semaphore_factory(PER_DOMAIN_CONCURRENCY)
        self._events: dict[str, list[float]] = {}

    @contextmanager
    def slot(self, host: str) -> Iterator[None]:
        """取得一次请求槽，并在进入前执行 RPM 与1至3秒间隔。"""
        now = self._clock()
        events = [timestamp for timestamp in self._events.get(host, []) if now - timestamp < 60]
        if len(events) >= PER_DOMAIN_RPM:
            self._sleep(max(0.0, 60 - (now - events[0])))
            now = self._clock()
            events = [timestamp for timestamp in events if now - timestamp < 60]
        low, high = REQUEST_INTERVAL_SECONDS
        self._sleep(low + (high - low) * min(1.0, max(0.0, self._random_source())))
        with self._semaphore:
            events.append(self._clock())
            self._events[host] = events
            yield


class BilibiliRecordedAdapter(CrawlerPort):
    """只从脱敏录制 fixture 映射视频、评论和字幕，不执行网络 I/O。"""

    def __init__(
        self, fixture_path: str, settings: Settings, asr_port: AsrPort | None = None
    ) -> None:
        """加载并冻结录制数据，缺记录时不会尝试联网补录。"""
        self._document = load_fixture(fixture_path)
        self._settings = settings
        self._asr_port = asr_port
        self._records = self._stable_records(self._document["records"])
        self._collected_at = _parse_utc(self._document["recorded_at"], "invalid_fixture_schema")

    @staticmethod
    def _stable_records(records: list[object]) -> dict[str, dict[str, Any]]:
        """按 fixture 顺序保留同一精确平台 ID 的第一条记录。"""
        result: dict[str, dict[str, Any]] = {}
        for record in records:
            if not isinstance(record, dict) or not isinstance(record.get("external_id"), str):
                raise DomainError("invalid_fixture_schema")
            try:
                external_id = _normalize_platform_id(record["external_id"])
            except DomainError:
                raise DomainError("invalid_fixture_schema") from None
            result.setdefault(external_id, record)
        return result

    def _record(self, video_ref: str) -> tuple[str, dict[str, Any]]:
        """返回规范 ID 与首条录制记录，未录制时稳定失败。"""
        external_id = normalize_video_ref(video_ref)
        record = self._records.get(external_id)
        if record is None:
            raise DomainError("invalid_bilibili_url")
        return external_id, record

    def _author_hash(self, author_ref: object) -> str:
        """用采集专用密钥生成不可逆作者摘要，绝不退化为裸 SHA-256。"""
        secret = self._settings.bilibili_author_hmac_secret
        if secret is None or not isinstance(author_ref, str) or not author_ref:
            raise DomainError("invalid_collection_config")
        return hmac.new(
            secret.get_secret_value().encode("utf-8"),
            author_ref.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _asr_transcript(self, external_id: str, record: dict[str, Any]) -> TranscriptPayload:
        """校验 fixture 音频后恰调用一次注入端口并重新固定结果。"""
        if self._asr_port is None:
            raise DomainError("asr_unavailable")
        audio = record.get("audio")
        if not isinstance(audio, dict) or set(audio) != {"base64", "media_type", "duration_ms"}:
            raise DomainError("invalid_asr_payload")
        try:
            audio_bytes = base64.b64decode(audio["base64"], validate=True)
            request = AsrRequest(
                video_ref=external_id,
                audio_bytes=audio_bytes,
                media_type=audio["media_type"],
                duration_ms=audio["duration_ms"],
                language=self._settings.bilibili_asr_language,
            )
        except (ValueError, TypeError):
            raise DomainError("invalid_asr_payload") from None
        validate_asr_request(request, self._settings)
        try:
            payload = self._asr_port.transcribe(request)
        except DomainError:
            raise
        except Exception:
            raise DomainError("asr_unavailable") from None
        if payload.video_ref != external_id or payload.source != "ASR":
            raise DomainError("invalid_asr_payload")
        return payload

    @staticmethod
    def _count(value: object) -> int | None:
        """校验平台可空计数，bool 与负值都视为外部坏数据。"""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DomainError("invalid_external_content")
        return value

    def fetch_video(self, video_ref: str) -> RecordedVideo:
        """把首条精确匹配录制记录映射为不可变视频 DTO。"""
        external_id, record = self._record(video_ref)
        truncated: list[str] = []
        title = sanitize_external_text(
            record.get("title"), MAX_TITLE_CODEPOINTS, "title", truncated
        )
        if not title:
            raise DomainError("invalid_external_content")
        author_value = record.get("author")
        author = None
        if author_value is not None:
            author = sanitize_external_text(
                author_value, MAX_AUTHOR_CODEPOINTS, "author", truncated
            )
        description_value = record.get("description")
        description = None
        if description_value is not None:
            description = sanitize_external_text(
                description_value, MAX_DESCRIPTION_CODEPOINTS, "description", truncated
            )
        raw_tags = record.get("tags")
        if not isinstance(raw_tags, list):
            raise DomainError("invalid_external_content")
        if len(raw_tags) > MAX_TAG_COUNT:
            truncated.append("tags")
        tags = tuple(
            sanitize_external_text(tag, MAX_TAG_CODEPOINTS, f"tags[{index}]", truncated)
            for index, tag in enumerate(raw_tags[:MAX_TAG_COUNT])
        )
        transcript = parse_transcript(external_id, record.get("transcript"), truncated)
        if transcript.source == "NONE" and self._settings.bilibili_asr_enabled:
            transcript = self._asr_transcript(external_id, record)
        published = record.get("published_at")
        published_at = (
            None if published is None else _parse_utc(published, "invalid_external_content")
        )
        views = self._count(record.get("views"))
        likes = self._count(record.get("likes"))
        content_value = {
            "description": description,
            "tags": tags,
            "title": title,
            "transcript_text": transcript.text,
        }
        content_hash = hashlib.sha256(_canonical_json(content_value).encode("utf-8")).hexdigest()
        metadata = {
            "schema_version": FIXTURE_SCHEMA_VERSION,
            "source_host": self._document["source_host"],
            "external_id": external_id,
            "retrieved_at": record.get("retrieved_at"),
            "http_status": record.get("http_status"),
            "payload_sha256": record.get("payload_sha256"),
            "truncated_fields": truncated,
        }
        raw_metadata_json = _canonical_json(metadata)
        if len(raw_metadata_json.encode("utf-8")) > MAX_RAW_METADATA_BYTES:
            raise DomainError("invalid_external_content")
        return RecordedVideo(
            platform="bilibili",
            external_id=external_id,
            canonical_url=canonical_url(external_id),
            title=title,
            author=author,
            description=description,
            tags=tags,
            transcript=transcript,
            published_at=published_at,
            collected_at=self._collected_at,
            views=views,
            likes=likes,
            content_hash=content_hash,
            raw_metadata_json=raw_metadata_json,
        )

    def fetch_comments(self, video_ref: str) -> Sequence[RecordedComment]:
        """稳定读取前5页、至多100条且按评论 ID 首条去重。"""
        external_id, record = self._record(video_ref)
        pages = record.get("comment_pages")
        if not isinstance(pages, list):
            raise DomainError("invalid_external_content")
        result: list[RecordedComment] = []
        seen: set[str] = set()
        for page in pages[:COMMENT_PAGE_LIMIT]:
            if not isinstance(page, list):
                raise DomainError("invalid_external_content")
            for raw in page:
                if len(result) >= COMMENT_COUNT_LIMIT:
                    return tuple(result)
                if not isinstance(raw, dict):
                    raise DomainError("invalid_external_content")
                comment_id = raw.get("external_comment_id")
                if not isinstance(comment_id, str) or not comment_id:
                    raise DomainError("invalid_external_content")
                if comment_id in seen:
                    continue
                seen.add(comment_id)
                content = sanitize_external_text(
                    raw.get("content"), MAX_COMMENT_CODEPOINTS, "comments.content", []
                )
                if not content:
                    raise DomainError("invalid_external_content")
                published = raw.get("published_at")
                result.append(
                    RecordedComment(
                        external_comment_id=comment_id,
                        video_ref=external_id,
                        parent_external_comment_id=raw.get("parent_external_comment_id"),
                        author_hash=self._author_hash(raw.get("author_ref")),
                        content=content,
                        like_count=self._count(raw.get("like_count")) or 0,
                        published_at=(
                            None
                            if published is None
                            else _parse_utc(published, "invalid_external_content")
                        ),
                        collected_at=self._collected_at,
                    )
                )
        return tuple(result)

    def search_by_keyword(self, keyword: str, limit: int, order: str = "pubdate") -> Sequence[str]:
        """在录制字段中离线匹配关键词并按首见 ID 稳定返回候选。

        Args:
            keyword: 待匹配关键词。
            limit: 最多返回的候选数。
            order: 与在线适配器一致的排序值；离线记录保持首见顺序。

        Returns:
            已按既有 BVID/av 规则验证的平台 ID。
        """
        normalized_keyword = normalize_keyword(keyword).casefold()
        checked_limit = validate_limit(limit, ceiling=DAILY_VIDEO_CEILING)
        if order not in {"pubdate", "click", "dm", "scores"}:
            raise DomainError("invalid_collection_config")
        result: list[str] = []
        for external_id, record in self._records.items():
            if not external_id.startswith("BV"):
                continue
            values = [record.get("title"), record.get("description"), *(record.get("tags") or [])]
            searchable = "\n".join(value for value in values if isinstance(value, str))
            if normalized_keyword in unicodedata.normalize("NFKC", searchable).casefold():
                result.append(external_id)
                if len(result) >= checked_limit:
                    break
        return tuple(result)
