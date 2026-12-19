"""卡18匿名B站HTTP采集适配器。"""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import re
import socket
import time
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from urllib.parse import quote, urlencode, urlsplit

import httpx

from app.adapters.bilibili import (
    ALLOWED_PORTS,
    ALLOWED_SCHEMES,
    ASR_MAX_AUDIO_BYTES,
    ASR_MAX_AUDIO_DURATION_SECONDS,
    BILIBILI_INPUT_HOSTS,
    COLLECTION_ERROR_CODES,
    DAILY_VIDEO_CEILING,
    HTTP_MAX_BODY_BYTES,
    HTTP_MAX_DECOMPRESSION_RATIO,
    MAX_AUTHOR_CODEPOINTS,
    MAX_COMMENT_CODEPOINTS,
    MAX_DESCRIPTION_CODEPOINTS,
    MAX_TAG_CODEPOINTS,
    MAX_TAG_COUNT,
    MAX_TITLE_CODEPOINTS,
    MAX_URL_CODEPOINTS,
    RequestPolicy,
    build_idempotency_key,
    canonical_url,
    normalize_keyword,
    normalize_video_ref,
    parse_transcript,
    retry_delays,
    sanitize_external_text,
    validate_asr_request,
    validate_limit,
    validate_response_limits,
)
from app.core.config import Settings
from app.domain.entities import (
    AsrRequest,
    DomainError,
    RecordedComment,
    RecordedVideo,
    TranscriptPayload,
)
from app.domain.ports import AsrPort, CrawlerPort

_BASE = "https://api.bilibili.com"
_HEADERS = {
    "User-Agent": "bao-kuan-xin-fa/1.0 (self-use research; no-cookie)",
    "Referer": "https://www.bilibili.com/",
}
# 卡18冻结的Wbi重排向量；当前录制适配器尚未包含HTTP协议常量。
_MIXIN_KEY_ENC_TAB = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)
_MAX_COMMENT_PAGES = 5
_MAX_COMMENTS = 100
_MIXIN = _MIXIN_KEY_ENC_TAB


class BilibiliHttpAdapter(CrawlerPort):
    """匿名读取B站公开元数据、评论与字幕，不写库也不回退fixture。"""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic_clock: Callable[[], float] = time.monotonic,
        random_source: Callable[[], float] = random.random,
        sleeper: Callable[[float], None] = time.sleep,
        dns_resolver: Callable[[str], Sequence[str]] | None = None,
        peer_resolver: Callable[[httpx.Response], str | None] | None = None,
        asr: AsrPort | None = None,
    ) -> None:
        """校验开关后才构造HTTP客户端；所有外部边界均可注入测试替身。"""
        if not settings.bilibili_http_enabled or settings.bilibili_author_hmac_secret is None:
            raise DomainError("invalid_collection_config")
        self._settings = settings
        self._secret = settings.bilibili_author_hmac_secret.get_secret_value().encode("utf-8")
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic_clock
        self._random = random_source
        self._sleep = sleeper
        self._dns = dns_resolver or self._resolve_dns
        self._peer = peer_resolver or self._response_peer
        self._asr = asr
        self._active_url_addresses: tuple[str, ...] | None = None
        self._mixin_key: str | None = None
        self._mixin_expires = 0.0
        self._policy = RequestPolicy(
            clock=monotonic_clock,
            sleep=sleeper,
            random_source=random_source,
            semaphore_factory=lambda count: __import__("threading").BoundedSemaphore(count),
        )
        self._client = client or httpx.Client(
            base_url=_BASE,
            transport=transport,
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=15.0, pool=5.0),
            trust_env=False,
            follow_redirects=False,
            headers=_HEADERS,
        )
        if client is not None:
            self._client.headers.update(_HEADERS)
            self._client.follow_redirects = False

    def fetch_video(self, video_ref: str) -> RecordedVideo:
        """获取视频、标签和字幕清单并映射为不可变视频DTO。"""
        external_id = self._normalize_input_ref(video_ref)
        _ = build_idempotency_key(external_id)
        collected_at = self._clock().astimezone(UTC)
        view = self._json("GET", "/x/web-interface/view", params={"bvid": external_id})
        data = self._data(view)
        tags_data = self._payload(
            self._json("GET", "/x/tag/archive/tags", params={"bvid": external_id})
        )
        if not isinstance(tags_data, list):
            raise DomainError("invalid_external_content")
        truncated: list[str] = []
        title = sanitize_external_text(
            data.get("title", ""), MAX_TITLE_CODEPOINTS, "title", truncated
        )
        owner = data.get("owner") or {}
        author_raw = owner.get("name") if isinstance(owner, dict) else None
        author = (
            None
            if author_raw is None
            else sanitize_external_text(author_raw, MAX_AUTHOR_CODEPOINTS, "author", truncated)
        )
        description_raw = data.get("desc", "")
        description = sanitize_external_text(
            description_raw, MAX_DESCRIPTION_CODEPOINTS, "description", truncated
        )
        tags = tuple(
            sanitize_external_text(item.get("tag_name", ""), MAX_TAG_CODEPOINTS, "tags", truncated)
            for item in tags_data[:MAX_TAG_COUNT]
            if isinstance(item, dict) and item.get("tag_name")
        )
        play = self._signed_json("/x/player/wbi/v2", {"bvid": external_id, "cid": data.get("cid")})
        subtitle = self._official_subtitle(external_id, self._data(play))
        if (
            subtitle.source == "NONE"
            and self._settings.bilibili_asr_enabled
            and self._asr is not None
        ):
            media_type, audio, duration = self._download_audio(external_id, data.get("cid"))
            request = AsrRequest(
                video_ref=external_id,
                audio_bytes=audio,
                media_type=media_type,
                duration_ms=duration,
                language="zh",
            )
            validate_asr_request(request, self._settings)
            subtitle = self._asr.transcribe(request)
        pubdate = data.get("pubdate")
        published = (
            datetime.fromtimestamp(pubdate, UTC)
            if isinstance(pubdate, int) and pubdate >= 0
            else None
        )
        stats = data.get("stat") or {}
        if not isinstance(stats, dict):
            raise DomainError("invalid_external_content")
        sanitized_summary = json.dumps(
            {"truncated_fields": truncated}, ensure_ascii=False, separators=(",", ":")
        )
        content_hash = hashlib.sha256(
            (title + "\n" + (description or "") + "\n" + (subtitle.text or "")).encode()
        ).hexdigest()
        return RecordedVideo(
            platform="bilibili",
            external_id=external_id,
            canonical_url=canonical_url(external_id),
            title=title,
            author=author,
            description=description or None,
            tags=tags,
            transcript=subtitle,
            published_at=published,
            collected_at=collected_at,
            views=self._optional_count(stats.get("view")),
            likes=self._optional_count(stats.get("like")),
            content_hash=content_hash,
            raw_metadata_json=sanitized_summary,
        )

    def fetch_comments(self, video_ref: str) -> Sequence[RecordedComment]:
        """以Wbi签名读取至多五页/一百条评论，作者只输出HMAC摘要。"""
        external_id = self._normalize_input_ref(video_ref)
        view = self._data(self._json("GET", "/x/web-interface/view", params={"bvid": external_id}))
        oid = view.get("aid")
        if not isinstance(oid, int) or oid <= 0:
            raise DomainError("invalid_external_content")
        comments: list[RecordedComment] = []
        cursor = 0
        for _ in range(_MAX_COMMENT_PAGES):
            result = self._signed_json(
                "/x/v2/reply/wbi/main",
                {
                    "oid": oid,
                    "type": 1,
                    "mode": 3,
                    "pagination_str": json.dumps({"offset": str(cursor)}, separators=(",", ":")),
                },
            )
            payload = self._data(result)
            replies = payload.get("replies") or []
            if not isinstance(replies, list) or not replies:
                break
            for reply in replies:
                self._append_comment(comments, reply, external_id, None)
                for child in reply.get("replies") or []:
                    self._append_comment(comments, child, external_id, str(reply.get("rpid")))
                if len(comments) >= _MAX_COMMENTS:
                    return tuple(comments[:_MAX_COMMENTS])
            next_cursor = payload.get("cursor", {}).get("pagination_reply", {}).get("next_offset")
            if not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        return tuple(comments)

    def search_by_keyword(self, keyword: str, limit: int, order: str = "pubdate") -> Sequence[str]:
        """签名搜索最多十页，仅交出首见且已验证的 BVID。

        Args:
            keyword: 待搜索关键词。
            limit: 每词最多返回的 BVID 数。
            order: B站公开排序值，默认按发布时间。

        Returns:
            按搜索首见顺序排列的合法 BVID；搜索标题等投影不入域。
        """
        normalized = normalize_keyword(keyword)
        checked_limit = validate_limit(
            limit, ceiling=min(self._settings.bilibili_daily_video_limit, DAILY_VIDEO_CEILING)
        )
        if order not in {"pubdate", "click", "dm", "scores"}:
            raise DomainError("invalid_collection_config")
        found: list[str] = []
        seen: set[str] = set()
        # 卡19冻结每词最多十页、每页实测20条；即使配置500，也至多得到200候选。
        for page in range(1, 11):
            data = self._search_page(normalized, page, order)
            result = data["result"]
            if not result:
                break
            for item in result:
                # 为什么：真实搜索页会混入非视频、缺 bvid 的条目，实测还有空 bvid；
                # 探针路径已逐条容错，批量搜索也只跳过坏条目，不能让它中断整批或占用名额。
                try:
                    bvid = self._search_bvid(item)
                except DomainError:
                    continue
                if bvid not in seen:
                    seen.add(bvid)
                    found.append(bvid)
                    if len(found) >= checked_limit:
                        return tuple(found)
            if page >= data["numPages"]:
                break
        return tuple(found)

    def fetch_popular_bvids(
        self, page: int = 1, page_size: int = 20
    ) -> tuple[tuple[str, ...], bool]:
        """读取热门页候选 BVID 与平台翻页终止标志。"""
        if (
            isinstance(page, bool)
            or not isinstance(page, int)
            or page < 1
            or isinstance(page_size, bool)
            or not isinstance(page_size, int)
            or page_size < 1
        ):
            raise DomainError("invalid_limit")
        data = self._data(
            self._json(
                "GET",
                "/x/web-interface/popular",
                params={"ps": page_size, "pn": page},
            )
        )
        items = data.get("list")
        no_more = data.get("no_more")
        if not isinstance(items, list) or not isinstance(no_more, bool):
            raise DomainError("invalid_external_content")
        return tuple(self._candidate_bvid(item) for item in items), no_more

    def list_weekly_issues(self) -> tuple[tuple[int, int], ...]:
        """读取周榜期号及状态，保留平台返回顺序。"""
        data = self._data(self._json("GET", "/x/web-interface/popular/series/list"))
        items = data.get("list")
        if not isinstance(items, list):
            raise DomainError("invalid_external_content")
        issues: list[tuple[int, int]] = []
        for item in items:
            if not isinstance(item, dict):
                raise DomainError("invalid_external_content")
            number, status = item.get("number"), item.get("status")
            if (
                isinstance(number, bool)
                or not isinstance(number, int)
                or number < 1
                or isinstance(status, bool)
                or not isinstance(status, int)
            ):
                raise DomainError("invalid_external_content")
            issues.append((number, status))
        return tuple(issues)

    def fetch_weekly_issue_bvids(self, number: int) -> tuple[str, ...]:
        """读取指定周榜期的视频候选 BVID，不转换为采集实体。"""
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise DomainError("invalid_limit")
        # 周榜单期接口实测要求 Wbi 参数；普通 GET 会返回平台动作要求。
        data = self._data(
            self._signed_json("/x/web-interface/popular/series/one", {"number": number})
        )
        items = data.get("list")
        if not isinstance(items, list):
            raise DomainError("invalid_external_content")
        return tuple(self._candidate_bvid(item) for item in items)

    @staticmethod
    def _candidate_bvid(item: object) -> str:
        """校验热门/周榜条目的 BVID，避免复用搜索投影解析规则。"""
        if not isinstance(item, dict):
            raise DomainError("invalid_external_content")
        value = item.get("bvid")
        if not isinstance(value, str) or not value.startswith("BV"):
            raise DomainError("invalid_external_content")
        try:
            normalized = normalize_video_ref(value)
        except DomainError:
            raise DomainError("invalid_external_content") from None
        if normalized != value:
            raise DomainError("invalid_external_content")
        return normalized

    def probe_search_videos(
        self, keyword: str, pages: int, order: str | None = None
    ) -> dict[str, object]:
        """只读抽样搜索候选，返回脱敏规模与分布统计。

        Args:
            keyword: 已由同一关键词校验器处理的搜索词。
            pages: 抽样页数，限1到5页。
            order: None 表示综合排序不传 order；click 表示热度排序。

        Returns:
            仅包含数量、分档、BVID与播放量的统计，不含搜索正文。
        """
        normalized = normalize_keyword(keyword)
        if isinstance(pages, bool) or not isinstance(pages, int) or not 1 <= pages <= 5:
            raise DomainError("invalid_limit")
        if order not in (None, "click"):
            raise DomainError("invalid_collection_config")
        collected: list[dict[str, object]] = []
        ceiling = 0
        for page in range(1, pages + 1):
            data = self._search_page(normalized, page, order)
            if page == 1:
                ceiling = data["numResults"]
            results = data["result"]
            if not results:
                break
            for item in results:
                collected.append(item)
            if page >= data["numPages"]:
                break

        plays: Counter[str] = Counter()
        ages: Counter[str] = Counter()
        durations: list[int] = []
        top: dict[str, int] = {}
        now = self._clock().timestamp()
        for item in collected:
            play = item.get("play")
            if isinstance(play, (int, float)) and not isinstance(play, bool) and play >= 0:
                count = int(play)
                # 卡19领域探针原口径：四档阈值帮助识别百万级头部和万级长尾。
                bucket = (
                    "≥100万"
                    if count >= 1_000_000
                    else "10万~100万"
                    if count >= 100_000
                    else "1万~10万"
                    if count >= 10_000
                    else "1千~1万"
                    if count >= 1_000
                    else "<1千"
                )
                plays[bucket] += 1
                # 为什么：分档按原始抽样逐条计数；头部按本次排序的 BVID 去重，缺失或非法 ID 不展示。
                try:
                    bvid = self._search_bvid(item)
                except DomainError:
                    pass
                else:
                    # 同一视频若各页播放量不同，以首次采到的值为准，避免重复条目占据头部。
                    top.setdefault(bvid, count)
            else:
                plays["未知"] += 1
            published = item.get("pubdate")
            if (
                isinstance(published, (int, float))
                and not isinstance(published, bool)
                and published > 0
            ):
                days = (now - float(published)) / 86400
                ages[
                    "近30天"
                    if days <= 30
                    else "近半年"
                    if days <= 180
                    else "近一年"
                    if days <= 365
                    else "一年以上"
                ] += 1
            else:
                ages["未知"] += 1
            duration = item.get("duration")
            if isinstance(duration, str) and ":" in duration:
                parts = duration.split(":")
                if all(part.isdecimal() for part in parts) and len(parts) in (2, 3):
                    seconds = 0
                    for part in parts:
                        seconds = seconds * 60 + int(part)
                    durations.append(seconds)
        durations.sort()
        low = sum(
            1 for item in collected if isinstance(item.get("play"), int) and item["play"] < 10_000
        )
        # 为什么：综合排序代表样本分布，热度排序只看上限；两次采样由 CLI 分别调用。
        verdict = (
            "没抽到候选"
            if not collected
            else "长尾为主"
            if order is None and low > len(collected) * 0.6
            else "有料"
        )
        return {
            "candidate_ceiling": ceiling,
            "sample_size": len(collected),
            "play_buckets": dict(plays),
            "age_buckets": dict(ages),
            "duration_seconds": {
                "min": durations[0],
                "median": durations[len(durations) // 2],
                "max": durations[-1],
            }
            if durations
            else None,
            "top5": [
                {"bvid": bvid, "play": play}
                for play, bvid in sorted(
                    ((play, bvid) for bvid, play in top.items()), reverse=True
                )[:5]
            ],
            "verdict": verdict,
        }

    def _search_page(self, keyword: str, page: int, order: str | None) -> dict[str, object]:
        """经既有 Wbi 签名链读取并校验实测搜索页形状。"""
        params: dict[str, object] = {"search_type": "video", "keyword": keyword, "page": page}
        if order is not None:
            params["order"] = order
        data = self._data(self._signed_json("/x/web-interface/wbi/search/type", params))
        if any(
            isinstance(data.get(key), bool) or not isinstance(data.get(key), int)
            for key in ("numResults", "numPages", "pagesize")
        ) or not isinstance(data.get("result"), list):
            raise DomainError("invalid_external_content")
        if data["numResults"] < 0 or data["numPages"] < 0 or data["pagesize"] != 20:
            raise DomainError("invalid_external_content")
        return data

    @staticmethod
    def _search_bvid(item: object) -> str:
        """只验证视频条目 BVID，不尝试从搜索投影拼装案例。"""
        if not isinstance(item, dict) or item.get("type") != "video":
            raise DomainError("invalid_external_content")
        value = item.get("bvid")
        if not isinstance(value, str) or not value.startswith("BV"):
            raise DomainError("invalid_external_content")
        try:
            normalized = normalize_video_ref(value)
        except DomainError:
            raise DomainError("invalid_external_content") from None
        if normalized != value:
            raise DomainError("invalid_external_content")
        return normalized

    def _json(self, method: str, path: str, *, params: dict[str, object] | None = None) -> object:
        """通过固定匿名请求策略读取有界JSON响应。"""
        delays = 0
        while True:
            try:
                # 限速仍由 RequestPolicy 负责；抖动进一步降低速率并打散请求节奏。
                self._sleep(2.0 + 6.0 * self._random())
                with self._policy.slot("api.bilibili.com"):
                    request = self._client.build_request(
                        method, path, params=params, headers=_HEADERS
                    )
                    response = self._client.send(request, stream=True)
            except (httpx.TimeoutException, httpx.NetworkError):
                if delays >= 3:
                    raise DomainError("collection_timeout") from None
                self._sleep(retry_delays("5xx", self._random)[delays])
                delays += 1
                continue
            if response.status_code == 403:
                raise DomainError("bilibili_action_required")
            if response.status_code == 429 and delays < 4:
                self._sleep(retry_delays("429", self._random)[delays])
                delays += 1
                continue
            if response.status_code >= 500 and delays < 3:
                self._sleep(retry_delays("5xx", self._random)[delays])
                delays += 1
                continue
            if response.status_code >= 400:
                raise DomainError("invalid_external_content")
            raw = self._read_limited(response, HTTP_MAX_BODY_BYTES)
            try:
                return json.loads(raw)
            except (ValueError, json.JSONDecodeError):
                raise DomainError("invalid_external_content") from None

    def _signed_json(self, path: str, params: dict[str, object]) -> object:
        """使用nav mixin签名Wbi参数，缓存30分钟并仅对缓存钥-403刷新一次。"""
        self._ensure_mixin()
        for attempt in range(2):
            signed = self._sign_params(params)
            result = self._json("GET", path, params=signed)
            if isinstance(result, dict) and result.get("code") == -403 and attempt == 0:
                self._mixin_key = None
                self._ensure_mixin(force=True)
                continue
            if isinstance(result, dict) and result.get("code") in (-403, -352, -412):
                raise DomainError("bilibili_action_required")
            return result
        raise DomainError("bilibili_action_required")

    def _ensure_mixin(self, force: bool = False) -> None:
        """从nav图片名提取Wbi钥并缓存1800秒。"""
        now = self._monotonic()
        if not force and self._mixin_key and now < self._mixin_expires:
            return
        # 匿名nav虽返回-101，仍会下发签名图片；其他接口继续严格要求code=0。
        result = self._json("GET", "/x/web-interface/nav")
        if isinstance(result, dict) and result.get("code") in (-352, -403, -412):
            raise DomainError("bilibili_action_required")
        if (
            not isinstance(result, dict)
            or result.get("code") not in (0, -101)
            or not isinstance(result.get("data"), dict)
        ):
            raise DomainError("invalid_external_content")
        nav = result["data"]
        images = nav.get("wbi_img")
        if not isinstance(images, dict):
            raise DomainError("invalid_external_content")
        keys = []
        for name in ("img_url", "sub_url"):
            url = images.get(name)
            basename = (
                urlsplit(url).path.rsplit("/", 1)[-1].split(".", 1)[0]
                if isinstance(url, str)
                else ""
            )
            if not re.fullmatch(r"[0-9a-fA-F]{32}", basename):
                raise DomainError("invalid_external_content")
            keys.append(basename)
        original = keys[0] + keys[1]
        self._mixin_key = "".join(original[index] for index in _MIXIN if index < len(original))[:32]
        self._mixin_expires = now + 1800

    def _sign_params(self, params: dict[str, object]) -> dict[str, str]:
        """按RFC3986参数序列生成w_rid，移除Wbi禁用字符。"""
        signed = {key: re.sub(r"[!'()*]", "", str(value)) for key, value in params.items()}
        signed["wts"] = str(int(self._clock().timestamp()))
        canonical = urlencode(sorted(signed.items()), quote_via=quote, safe="")
        signed["w_rid"] = hashlib.md5((canonical + self._mixin_key).encode()).hexdigest()
        return signed

    def _official_subtitle(self, video_ref: str, data: dict[str, object]) -> TranscriptPayload:
        """取首条官方字幕，统一转成既有严格字幕解析器输入。"""
        subtitle = data.get("subtitle")
        tracks = subtitle.get("subtitles") if isinstance(subtitle, dict) else None
        if not isinstance(tracks, list) or not tracks:
            return parse_transcript(video_ref, {"state": "MISSING", "segments": []})
        track = next(
            (item for item in tracks if isinstance(item, dict) and item.get("subtitle_url")), None
        )
        if track is None:
            return parse_transcript(video_ref, {"state": "MISSING", "segments": []})
        url = str(track["subtitle_url"])
        if url.startswith("//"):
            url = "https:" + url
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.fragment
        ):
            raise DomainError("unsafe_bilibili_url")
        payload = self._json_absolute(url)
        body = payload.get("body") if isinstance(payload, dict) else None
        if not isinstance(body, list):
            raise DomainError("invalid_subtitle_payload")
        segments = []
        for index, item in enumerate(body):
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("from"), (int, float))
                or not isinstance(item.get("to"), (int, float))
            ):
                raise DomainError("invalid_subtitle_payload")
            segments.append(
                {
                    "seq": index,
                    "start_ms": round(item["from"] * 1000),
                    "end_ms": round(item["to"] * 1000),
                    "text": item.get("content"),
                }
            )
        return parse_transcript(video_ref, {"state": "OFFICIAL", "segments": segments})

    def _download_audio(self, video_ref: str, cid: object) -> tuple[str, bytes, int]:
        """取playurl绑定音轨并复验HTTPS、公网DNS和媒体大小后返回内存bytes。"""
        result = self._data(
            self._signed_json("/x/player/wbi/playurl", {"bvid": video_ref, "cid": cid, "fnval": 16})
        )
        dash = result.get("dash")
        durl = dash.get("audio") if isinstance(dash, dict) else None
        if not isinstance(durl, list) or not durl or not isinstance(durl[0], dict):
            raise DomainError("invalid_external_content")
        # 为什么：真实匿名playurl返回多条音轨（实测3条），因此确定地取第一条。
        # 卡面只约束“只接受响应绑定URL”，没有限制音轨条数。
        item = durl[0]
        media_url = item.get("baseUrl") or item.get("base_url")
        if not isinstance(media_url, str) or not media_url:
            raise DomainError("invalid_external_content")
        parts = urlsplit(media_url) if isinstance(media_url, str) else None
        if (
            parts is None
            or parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.fragment
        ):
            raise DomainError("unsafe_bilibili_url")
        # 为什么：真实mcdn媒体URL实测使用8082端口。SSRF控制点是主机与对端均校验为公网地址，
        # 端口不是攻击面；URL来自平台响应而非用户输入（用户已批准）。
        addresses = self._resolve_public_addresses(parts.hostname)
        request = self._client.build_request("GET", media_url, headers=_HEADERS, timeout=15.0)
        response = self._client.send(request, stream=True, follow_redirects=False)
        peer = self._peer(response)
        if (
            response.status_code != 200
            or peer is None
        ):
            raise DomainError("unsafe_bilibili_url")
        self._validate_peer(peer, addresses)
        audio = self._read_limited(
            response,
            min(self._settings.bilibili_asr_max_audio_bytes, ASR_MAX_AUDIO_BYTES),
            too_large_code="asr_input_too_large",
        )
        allowed_media_types = {"audio/mpeg", "audio/mp4", "audio/wav"}
        # 为什么：CDN实测头为video/mp4（fMP4容器），但DASH条目给出audio/mp4，应优先相信轨道声明。
        media_type = next(
            (
                value.strip().lower().split(";", 1)[0]
                for value in (
                    item.get("mimeType"),
                    item.get("mime_type"),
                    response.headers.get("content-type", ""),
                )
                if isinstance(value, str)
                and value.strip().lower().split(";", 1)[0] in allowed_media_types
            ),
            None,
        )
        if media_type is None:
            raise DomainError("invalid_asr_payload")
        # 为什么：真实响应将时长放在dash.duration（秒）和顶层timelength（毫秒），
        # 音轨条目没有length。
        dash_duration = dash.get("duration") if isinstance(dash, dict) else None
        valid_dash_duration = (
            isinstance(dash_duration, (int, float))
            and not isinstance(dash_duration, bool)
            and dash_duration > 0
        )
        if valid_dash_duration:
            duration_ms = round(dash_duration * 1000)
            duration_seconds = dash_duration
        else:
            timelength = result.get("timelength")
            if isinstance(timelength, int) and not isinstance(timelength, bool) and timelength > 0:
                duration_ms = timelength
                duration_seconds = timelength / 1000
            else:
                raise DomainError("invalid_asr_payload")
        if duration_seconds > min(
            self._settings.bilibili_asr_max_audio_duration_seconds,
            ASR_MAX_AUDIO_DURATION_SECONDS,
        ):
            raise DomainError("asr_input_too_long")
        return media_type, audio, duration_ms

    def _json_absolute(self, url: str) -> object:
        """请求字幕清单中的HTTPS URL，禁止重定向并限制响应体。"""
        parts = urlsplit(url)
        if parts.hostname is None or parts.scheme != "https":
            raise DomainError("unsafe_bilibili_url")
        request = self._client.build_request("GET", url, headers=_HEADERS)
        response = self._client.send(request, stream=True, follow_redirects=False)
        if response.status_code != 200:
            raise DomainError("invalid_external_content")
        try:
            return json.loads(self._read_limited(response, HTTP_MAX_BODY_BYTES))
        except ValueError:
            raise DomainError("invalid_subtitle_payload") from None

    @staticmethod
    def _response_peer(response: httpx.Response) -> str | None:
        """从HTTPX响应扩展读取真实连接对端；缺失信息留给调用方按拒绝处理。"""
        stream = response.extensions.get("network_stream")
        if stream is None:
            return None
        try:
            address = stream.get_extra_info("server_addr")
        except (AttributeError, OSError):
            return None
        return address[0] if isinstance(address, tuple) and address else None

    def _validate_input_url(self, value: str) -> tuple[str, ...] | None:
        """在HTTP前检查调用方URL结构并解析全部地址；裸ID保持原有直通。"""
        if "://" not in value:
            return None
        try:
            parts = urlsplit(value)
            port = parts.port
        except ValueError:
            raise DomainError("unsafe_bilibili_url") from None
        host = parts.hostname.lower() if parts.hostname else None
        if (
            len(value) > MAX_URL_CODEPOINTS
            or parts.scheme.lower() not in ALLOWED_SCHEMES
            or host not in BILIBILI_INPUT_HOSTS
            or parts.username is not None
            or parts.password is not None
            or port not in ALLOWED_PORTS
        ):
            raise DomainError("unsafe_bilibili_url")
        try:
            import ipaddress

            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise DomainError("unsafe_bilibili_url")
        return self._resolve_public_addresses(host)

    def _normalize_input_ref(self, value: str) -> str:
        """裸ID直接归一化，URL依次经过DNS预检、连接对端绑定和冻结归一化。"""
        addresses = self._validate_input_url(value)
        if addresses is None:
            return normalize_video_ref(value)
        peer = self._probe_input_url(value, addresses)
        return normalize_video_ref(value, dns_addresses=addresses, peer_ip=peer)

    def _probe_input_url(self, value: str, addresses: Sequence[str]) -> str:
        """建立调用方URL的真实连接并在读取页面正文前绑定公网对端。"""
        request = self._client.build_request("GET", value, headers=_HEADERS)
        response = self._client.send(request, stream=True, follow_redirects=False)
        peer = self._peer(response)
        try:
            self._validate_peer(peer, addresses)
        finally:
            response.close()
        return peer

    def _resolve_public_addresses(self, host: str) -> tuple[str, ...]:
        """解析DNS并要求每个结果都是公网单播地址。"""
        import ipaddress

        try:
            addresses = tuple(self._dns(host))
            if not addresses or any(
                not self._is_public_ip(address) or ipaddress.ip_address(address).is_multicast
                for address in addresses
            ):
                raise DomainError("unsafe_bilibili_url")
        except (ValueError, OSError):
            raise DomainError("unsafe_bilibili_url") from None
        return addresses

    def _validate_peer(self, peer: str | None, addresses: Sequence[str]) -> None:
        """在正文读取前要求对端属于已校验的公网DNS集合。"""
        if peer is None or peer not in addresses or not self._is_public_ip(peer):
            raise DomainError("unsafe_bilibili_url")

    @staticmethod
    def _read_limited(
        response: httpx.Response, limit: int, *, too_large_code: str = "response_too_large"
    ) -> bytes:
        """流式累计传输与解压字节，超限时立即关闭响应并丢弃正文。"""
        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except ValueError:
                declared_length = -1
            if declared_length > limit:
                response.close()
                raise DomainError(too_large_code)
        chunks: list[bytes] = []
        decompressed_size = 0
        try:
            for chunk in response.iter_bytes():
                decompressed_size += len(chunk)
                compressed_size = response.num_bytes_downloaded or (
                    declared_length if content_length is not None and declared_length >= 0 else 0
                )
                if compressed_size == 0 and not response.headers.get("content-encoding"):
                    compressed_size = decompressed_size
                if too_large_code == "response_too_large":
                    validate_response_limits(compressed_size, decompressed_size)
                elif decompressed_size and (
                    compressed_size == 0
                    or decompressed_size / compressed_size > HTTP_MAX_DECOMPRESSION_RATIO
                ):
                    raise DomainError("response_too_large")
                if decompressed_size > limit:
                    raise DomainError(too_large_code)
                chunks.append(chunk)
        except DomainError:
            response.close()
            raise
        finally:
            response.close()
        return b"".join(chunks)

    def _append_comment(
        self, output: list[RecordedComment], raw: object, video_ref: str, parent: str | None
    ) -> None:
        """清洗单条评论并以作者专用HMAC替代平台身份。"""
        if not isinstance(raw, dict) or not isinstance(raw.get("rpid"), int):
            raise DomainError("invalid_external_content")
        content = raw.get("content") or {}
        member = raw.get("member") or {}
        message = sanitize_external_text(
            content.get("message", "") if isinstance(content, dict) else "",
            MAX_COMMENT_CODEPOINTS,
            "comment",
            [],
        )
        if not message:
            return
        mid = member.get("mid", "") if isinstance(member, dict) else ""
        author_hash = hmac.new(self._secret, str(mid).encode(), hashlib.sha256).hexdigest()
        ctime = raw.get("ctime")
        output.append(
            RecordedComment(
                external_comment_id=str(raw["rpid"]),
                video_ref=video_ref,
                parent_external_comment_id=parent,
                author_hash=author_hash,
                content=message,
                like_count=max(0, int(raw.get("like", 0))),
                published_at=datetime.fromtimestamp(ctime, UTC)
                if isinstance(ctime, int) and ctime >= 0
                else None,
                collected_at=self._clock().astimezone(UTC),
            )
        )

    @staticmethod
    def _data(result: object) -> dict[str, object]:
        """验证平台响应成功信封并返回data对象。"""
        data = BilibiliHttpAdapter._payload(result)
        if not isinstance(data, dict):
            raise BilibiliHttpAdapter._error("invalid_external_content")
        return data

    @staticmethod
    def _payload(result: object) -> object:
        """验证平台成功信封并保留对象或列表形态的data。"""
        if isinstance(result, dict) and result.get("code") in (-352, -403, -412):
            raise BilibiliHttpAdapter._error("bilibili_action_required")
        if (
            not isinstance(result, dict)
            or result.get("code") != 0
            or not isinstance(result.get("data"), (dict, list))
        ):
            raise BilibiliHttpAdapter._error("invalid_external_content")
        return result["data"]

    @staticmethod
    def _error(code: str) -> DomainError:
        """确保HTTP失败只使用冻结采集错误码集合。"""
        return DomainError(code if code in COLLECTION_ERROR_CODES else "invalid_collection_config")

    @staticmethod
    def _optional_count(value: object) -> int | None:
        """将非负整数统计值映射到DTO，拒绝布尔及负值。"""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DomainError("invalid_external_content")
        return value

    @staticmethod
    def _resolve_dns(host: str) -> Sequence[str]:
        """解析媒体域名全部地址供公网边界检查。"""
        try:
            return tuple(
                {record[4][0] for record in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
            )
        except OSError:
            raise DomainError("unsafe_bilibili_url") from None

    @staticmethod
    def _is_public_ip(value: str) -> bool:
        """判断地址是否可公网路由。"""
        import ipaddress

        try:
            return ipaddress.ip_address(value).is_global
        except ValueError:
            return False
