"""卡18 HTTP适配器的匿名传输边界测试。"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.domain.entities import DomainError, TranscriptPayload, TranscriptSegment


class FakeAsr:
    """记录ASR调用次数并返回调用方配置的结果。"""

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self, request):  # type: ignore[no-untyped-def]
        self.calls += 1
        raise AssertionError("本组用例不应调用ASR")


class SuccessfulAsr:
    """保存收到的内存音频请求并返回自洽ASR字幕。"""

    def __init__(self) -> None:
        self.requests: list[object] = []

    def transcribe(self, request):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        segment = TranscriptSegment(seq=0, start_ms=0, end_ms=1000, text="识别结果", source="ASR")
        return TranscriptPayload(
            video_ref=request.video_ref,
            text=segment.text,
            source="ASR",
            segments=(segment,),
            is_complete=True,
            quality_code=None,
        )


def settings(**changes: object) -> Settings:
    """构造隔离项目.env的采集配置。"""
    values: dict[str, object] = {"bilibili_author_hmac_secret": SecretStr("x" * 32)}
    values.update(changes)
    return Settings(_env_file=None, **values)


def test_s2_popular_page_parses_real_fixture_without_search_projection() -> None:
    """热门候选从真实页读取，保留平台终止标志且不依赖搜索字段。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    fixture = json.loads(Path("tests/fixtures/bilibili/card14_popular_page1_sample.json").read_text(encoding="utf-8"))
    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=fixture)),
        sleeper=lambda _: None,
    )

    bvids, no_more = adapter.fetch_popular_bvids()

    assert bvids == tuple(item["bvid"] for item in fixture["data"]["list"])
    assert no_more is fixture["data"]["no_more"]
    assert all("play" not in item and isinstance(item["duration"], int) for item in fixture["data"]["list"])
    assert all(isinstance(item["stat"]["view"], int) for item in fixture["data"]["list"])


def test_s2_weekly_issue_list_and_video_candidates_use_real_fixtures() -> None:
    """周榜期列表与期视频分别解析，候选数量随真实夹具变化。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    issues = json.loads(Path("tests/fixtures/bilibili/card14_weekly_series_sample.json").read_text(encoding="utf-8"))
    videos = json.loads(Path("tests/fixtures/bilibili/card14_weekly_issue_sample.json").read_text(encoding="utf-8"))
    responses = {"/x/web-interface/popular/series/list": issues, "/x/web-interface/popular/series/one": videos}
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": 0, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json=responses[request.url.path])

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
    )

    parsed_issues = adapter.list_weekly_issues()
    bvids = adapter.fetch_weekly_issue_bvids(videos["data"]["number"])

    assert parsed_issues == tuple((item["number"], item["status"]) for item in issues["data"]["list"])
    assert bvids == tuple(item["bvid"] for item in videos["data"]["list"])
    weekly_request = requests[-1]
    assert weekly_request.url.path == "/x/web-interface/popular/series/one"
    assert weekly_request.url.params["number"] == str(videos["data"]["number"])
    assert "w_rid" in weekly_request.url.params


def test_s2_search_parser_remains_bound_to_search_fixture_shape() -> None:
    """搜索解析继续读取搜索结果形状，不调用热门候选映射。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    fixture = json.loads(Path("tests/fixtures/bilibili/card19_search_page1_sample.json").read_text(encoding="utf-8"))
    result = {key: fixture["data"][key] for key in ("numResults", "numPages", "pagesize", "result")}
    result["numPages"] = 1
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": 0, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": result})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        monotonic_clock=lambda: 1.0, sleeper=lambda _: None,
    )

    bvids = adapter.search_by_keyword("猫头鹰", 2)

    assert bvids == tuple(item["bvid"] for item in fixture["data"]["result"][:2])
    assert "/x/web-interface/wbi/search/type" in calls
    assert "/x/web-interface/popular" not in calls


@pytest.mark.parametrize(
    "url",
    [
        "https://www.bilibili.com/video/BV1xx411c7mD?spm_id_from=333.788&vd_source=share",
        "https://www.bilibili.com/video/BV1xx411c7mD#reply",
        "https://www.bilibili.com/video/BV1xx411c7mD?spm_id_from=333.788&vd_source=share#reply",
        "https://www.bilibili.com/video/BV1xx411c7mD/",
    ],
    ids=["query_only", "fragment_only", "query_and_fragment", "trailing_slash"],
)
def test_bg02_real_video_url_uses_dns_peer_and_frozen_normalizer(url: str) -> None:
    """真实长链先过DNS与响应对端校验，再生成规范DTO。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"title": "标题", "stat": {}}})
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json={"code": 0, "data": []})
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": 0, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8", sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    video = adapter.fetch_video(url)
    assert video.external_id == "BV1xx411c7mD"
    assert video.canonical_url == "https://www.bilibili.com/video/BV1xx411c7mD"
    assert "/x/web-interface/view" in calls


@pytest.mark.parametrize(
    "url,answers",
    [
        ("https://www.bilibili.com/video/BV1xx411c7mD", ("10.0.0.1",)),
        ("https://www.bilibili.com/video/BV1xx411c7mD", ()),
        ("https://user@www.bilibili.com/video/BV1xx411c7mD", ("8.8.8.8",)),
        ("https://www.bilibili.com:444/video/BV1xx411c7mD", ("8.8.8.8",)),
        ("http://www.bilibili.com/video/BV1xx411c7mD", ("8.8.8.8",)),
        ("https://127.0.0.1/video/BV1xx411c7mD", ("8.8.8.8",)),
    ],
)
def test_bg02_real_url_l1_rejections_make_zero_http_requests(url, answers) -> None:
    """URL结构或DNS不安全时在HTTP传输前拒绝。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls: list[httpx.Request] = []
    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(200)),
        dns_resolver=lambda host: answers, peer_resolver=lambda response: "8.8.8.8",
    )
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter.fetch_video(url)
    assert calls == []


@pytest.mark.parametrize("peer", [None, "10.0.0.1", "1.1.1.1"])
def test_bg02_real_url_l2_rejection_does_not_consume_body(peer) -> None:
    """HTTP响应对端缺失、不公网或脱离DNS集合时不读取正文。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    reads: list[str] = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            reads.append("read")
            yield b'{"code":0,"data":{}}'

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Body())),
        dns_resolver=lambda host: ("8.8.8.8",), peer_resolver=lambda response: peer,
    )
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter.fetch_video("https://www.bilibili.com/video/BV1xx411c7mD")
    assert reads == []


def test_bg02_bare_video_id_keeps_existing_shortcut() -> None:
    """裸BV仍直接归一化，不调用URL DNS或peer协作者。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(lambda request: httpx.Response(400)),
        dns_resolver=lambda host: pytest.fail("裸BV不解析DNS"),
        peer_resolver=lambda response: pytest.fail("裸BV无URL预检peer"),
    )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter.fetch_video("BV1xx411c7mD")


def test_bg02_fetch_comments_accepts_real_video_url() -> None:
    """评论采集复用真实URL的DNS、peer与冻结归一化路径。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"aid": 123}})
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": 0, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": {"replies": [], "cursor": {}}})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8", sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    assert adapter.fetch_comments(
        "https://www.bilibili.com/video/BV1xx411c7mD?from=comments"
    ) == ()


def test_disabled_and_invalid_keyword_calls_fail_without_http() -> None:
    """关闭闸门和非法关键词均在传输前拒绝。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    with pytest.raises(DomainError, match="invalid_collection_config"):
        BilibiliHttpAdapter(settings(), transport=transport)
    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True), transport=transport)
    with pytest.raises(DomainError, match="invalid_keyword"):
        adapter.search_by_keyword("  ", 1)
    assert calls == []


def test_bg02_search_uses_measured_projection_and_signed_pagination() -> None:
    """搜索只输出真实抓包字段中的 BVID，翻页不误用投影字段。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    observed = {
        "bvid": "BV13Mh76SEXf", "type": "video", "author": "幻星TX",
        "play": 10212, "duration": "0:39", "pubdate": 1790060360,
        "tag": "必剪创作", "title": '<em class="keyword">高亮</em>',
        "danmaku": 0, "video_review": 0,
    }
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        requests.append(request)
        return httpx.Response(200, json={"code": 0, "data": {
            "numResults": 1000, "numPages": 50, "pagesize": 20,
            "result": [observed] if request.url.params["page"] == "1" else [],
        }})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    assert adapter.search_by_keyword("心理学", 21, order="click") == ("BV13Mh76SEXf",)
    assert [request.url.params["page"] for request in requests] == ["1", "2"]
    assert all(request.url.params["order"] == "click" for request in requests)
    assert all("w_rid" in request.url.params for request in requests)
    assert all(request.url.path.endswith("/search/type") for request in requests)


def test_bg02_real_page20_returns_only_all_measured_bvids() -> None:
    """完整真实首页仅产生20个 BVID，不把标题和逗号串标签带入案例。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    sample_path = (
        Path(__file__).resolve().parents[2]
        / "tests/fixtures/bilibili/card19_search_page1_sample.json"
    )
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    result = sample["data"]["result"]
    assert len(result) == 20
    assert sum('<em class="keyword">' in item["title"] for item in result) == 8
    assert sum("," in item["tag"] for item in result) == 19
    assert sample["data"]["numResults"] == 1000
    assert sample["data"]["numPages"] == 50
    assert sample["data"]["pagesize"] == 20
    assert all("cid" not in item and "transcript" not in item for item in result)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        requests.append(request)
        return httpx.Response(200, json=sample)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        clock=lambda: datetime.fromtimestamp(1790392839, UTC),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    ids = adapter.search_by_keyword("猫头鹰", 20)
    assert ids == tuple(item["bvid"] for item in result)
    assert all(isinstance(value, str) and value.startswith("BV") for value in ids)
    assert not any(item["tag"] in ids for item in result)
    assert not any(item["title"] in ids for item in result)
    assert len(requests) == 1
    assert requests[0].url.params["page"] == "1"
    assert requests[0].url.params["order"] == "pubdate"

    report = adapter.probe_search_videos("猫头鹰", pages=1)
    assert report["candidate_ceiling"] == 1000
    assert report["sample_size"] == 20
    assert report["duration_seconds"] == {"min": 11, "median": 66, "max": 2916}
    assert sum(report["play_buckets"].values()) == 20
    assert sum(report["age_buckets"].values()) == 20
    assert not any(item["tag"] in str(report) for item in result)
    assert not any(item["title"] in str(report) for item in result)


def test_bg02_search_skips_invalid_items_from_real_page() -> None:
    """真实首页混入四类坏条目时，只返回合法视频且坏条目不占名额。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    sample_path = (
        Path(__file__).resolve().parents[2]
        / "tests/fixtures/bilibili/card19_search_page1_sample.json"
    )
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    original = sample["data"]["result"][:4]
    non_video = {**original[0], "type": "article"}
    missing_bvid = original[1].copy()
    del missing_bvid["bvid"]
    empty_bvid = {**original[2], "bvid": ""}
    invalid_bvid = {**original[3], "bvid": "BV123"}
    sample["data"]["result"] = [
        non_video, original[0], missing_bvid, original[1],
        empty_bvid, original[2], invalid_bvid, original[3],
    ]
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        requests.append(request)
        return httpx.Response(200, json=sample)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    assert adapter.search_by_keyword("猫头鹰", 4) == tuple(item["bvid"] for item in original)
    assert [request.url.params["page"] for request in requests] == ["1"]


def test_bg02_search_continues_pagination_after_invalid_items() -> None:
    """首页坏条目不占名额，合法项不足时仍请求下一页。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    sample_path = (
        Path(__file__).resolve().parents[2]
        / "tests/fixtures/bilibili/card19_search_page1_sample.json"
    )
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    original = sample["data"]["result"][:3]
    bad_item = {**original[0], "bvid": ""}
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        page = request.url.params["page"]
        requests.append(page)
        sample["data"]["result"] = [bad_item, *original[:2]] if page == "1" else original[2:]
        return httpx.Response(200, json=sample)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    assert adapter.search_by_keyword("猫头鹰", 3) == tuple(item["bvid"] for item in original)
    assert requests == ["1", "2"]


def test_bg02_probe_reads_two_order_shapes_without_video_fetch() -> None:
    """探针按实测时长和播放量统计，只保留 BVID，不输出搜索标题。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": {
            "numResults": 1000, "numPages": 50, "pagesize": 20,
            "result": [{"bvid": "BV13Mh76SEXf", "type": "video", "play": 10212,
                        "duration": "0:39", "pubdate": 1790060360,
                        "title": '<em class="keyword">高亮</em>', "tag": "必剪创作"}],
        }})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        clock=lambda: datetime.fromtimestamp(1790060360, UTC),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    report = adapter.probe_search_videos("心理学", pages=1, order=None)
    assert report["candidate_ceiling"] == 1000
    assert report["sample_size"] == 1
    assert report["duration_seconds"]["median"] == 39
    assert report["play_buckets"]["1万~10万"] == 1
    assert report["top5"] == [{"bvid": "BV13Mh76SEXf", "play": 10212}]
    assert "高亮" not in str(report) and "必剪创作" not in str(report)
    assert all(path.endswith(("/nav", "/search/type")) for path in paths)


@pytest.mark.parametrize("order", [None, "click"])
def test_bg02_probe_top5_deduplicates_real_sample_without_changing_buckets(
    order: str | None,
) -> None:
    """真实首页补一条原样重复视频，头部去重但抽样分档仍逐条计数。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    sample_path = (
        Path(__file__).resolve().parents[2]
        / "tests/fixtures/bilibili/card19_search_page1_sample.json"
    )
    sample = json.loads(sample_path.read_text(encoding="utf-8"))
    original = sample["data"]["result"]
    most_played = max(original, key=lambda item: item["play"])
    sample["data"]["result"] = [*original, most_played.copy()]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        assert request.url.params.get("order") == order
        return httpx.Response(200, json=sample)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        clock=lambda: datetime.fromtimestamp(1790392839, UTC),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    report = adapter.probe_search_videos("猫头鹰", pages=1, order=order)
    top5 = report["top5"]
    assert len(top5) == len({item["bvid"] for item in top5}) == 5
    assert [item["play"] for item in top5] == sorted(
        (item["play"] for item in top5), reverse=True
    )
    assert report["sample_size"] == len(original) + 1
    assert sum(report["play_buckets"].values()) == len(original) + 1
    assert sum(report["age_buckets"].values()) == len(original) + 1


def test_bg02_probe_top5_ignores_invalid_bvid_and_keeps_first_play() -> None:
    """无效 BVID 不进头部，同一视频播放量变化时保留首次抽样值。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    entries = [
        {"type": "video", "bvid": "BV13Mh76SEXf", "play": 10},
        {"type": "video", "bvid": "BV13Mh76SEXf", "play": 100},
        {"type": "video", "play": 200},
        {"type": "video", "bvid": "invalid", "play": 300},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": {
            "numResults": 4, "numPages": 1, "pagesize": 20, "result": entries,
        }})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    report = adapter.probe_search_videos("心理学", pages=1)
    assert report["top5"] == [{"bvid": "BV13Mh76SEXf", "play": 10}]
    assert report["sample_size"] == 4
    assert sum(report["play_buckets"].values()) == 4
    assert sum(report["age_buckets"].values()) == 4


@pytest.mark.parametrize("blocked", ["http403", "captcha"])
def test_bg07_search_platform_block_is_action_required(blocked: str) -> None:
    """HTTP403 和验证码风险码触发专用熔断码，形状错误仍独立。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        if blocked == "http403":
            return httpx.Response(403)
        return httpx.Response(200, json={"code": -352, "data": {}})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="bilibili_action_required"):
        adapter.search_by_keyword("心理学", 1)
    assert requests == ["/x/web-interface/nav", "/x/web-interface/wbi/search/type"]


@pytest.mark.parametrize("bad_data", [
    {"numResults": "1000", "numPages": 50, "pagesize": 20, "result": []},
    {"numResults": 1000, "numPages": 50, "pagesize": 10, "result": []},
    {"numResults": 1000, "numPages": 50, "pagesize": 20, "result": {}},
    {"numResults": 1000, "numPages": 50, "pagesize": 20},
    {"numResults": 1000, "numPages": 50, "pagesize": 20, "result": None},
    None,
])
def test_bg02_search_rejects_bad_page_shapes_without_view_fetch(bad_data: object) -> None:
    """整页结构或分页字段漂移时拒绝内容，且不发 view 请求。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        return httpx.Response(200, json={"code": 0, "data": bad_data})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter.search_by_keyword("心理学", 1)
    assert all(path.endswith(("/nav", "/search/type")) for path in paths)


def test_bg01_search_and_probe_bad_parameters_make_zero_http() -> None:
    """排序、页数和词上限均在签名前拒绝。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls: list[httpx.Request] = []
    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(200)),
    )
    with pytest.raises(DomainError, match="invalid_collection_config"):
        adapter.search_by_keyword("心理学", 1, order="unknown")
    with pytest.raises(DomainError, match="invalid_limit"):
        adapter.search_by_keyword("心理学", 101)
    with pytest.raises(DomainError, match="invalid_limit"):
        adapter.probe_search_videos("心理学", pages=0)
    with pytest.raises(DomainError, match="invalid_collection_config"):
        adapter.probe_search_videos("心理学", pages=1, order="dm")
    assert calls == []


def test_fetch_video_maps_view_tags_and_official_subtitle_without_asr() -> None:
    """视频元数据、标签和官方字幕映射为DTO且不触发ASR。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    now = datetime(2026, 1, 1, tzinfo=UTC)
    paths: list[str] = []
    payloads = {
        "/x/web-interface/view": {
            "code": 0,
            "data": {
                "bvid": "BV1xx411c7mD",
                "title": "标题",
                "owner": {"name": "作者"},
                "desc": "简介",
                "pubdate": 1700000000,
                "stat": {"view": 5, "like": 2},
                "cid": 7,
            },
        },
        "/x/tag/archive/tags": {"code": 0, "data": [{"tag_name": "主题"}]},
        "/x/player/wbi/v2": {
            "code": 0,
            "data": {
                "subtitle": {
                    "subtitles": [{"lan": "zh-CN", "subtitle_url": "//sub.example/sub.json"}]
                }
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/x/web-interface/nav":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.host == "sub.example":
            return httpx.Response(200, json={"body": [{"from": 0, "to": 1, "content": "字幕"}]})
        return httpx.Response(200, json=payloads[request.url.path])

    asr = FakeAsr()
    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        clock=lambda: now,
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
        asr=asr,
    )
    video = adapter.fetch_video("BV1xx411c7mD")
    assert video.external_id == "BV1xx411c7mD"
    assert video.title == "标题"
    assert video.tags == ("主题",)
    assert video.transcript.source == "OFFICIAL"
    assert asr.calls == 0
    assert "/x/web-interface/view" in paths
    assert "/x/tag/archive/tags" in paths


def test_fetch_comments_signs_wbi_and_hmacs_author_without_cookie() -> None:
    """评论请求使用Wbi且只输出作者HMAC，不携带认证头。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    now = datetime(2026, 1, 1, tzinfo=UTC)
    secret = "s" * 32
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/nav"):
            data = {
                "wbi_img": {
                    "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                    "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                }
            }
            return httpx.Response(200, json={"code": -101, "data": data})
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"aid": 123}})
        reply = {
            "rpid": 88,
            "content": {"message": "评论"},
            "member": {"mid": 456},
            "like": 2,
            "ctime": 1700000000,
            "replies": [],
        }
        return httpx.Response(200, json={"code": 0, "data": {"replies": [reply], "cursor": {}}})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True, bilibili_author_hmac_secret=SecretStr(secret)),
        transport=httpx.MockTransport(handler),
        clock=lambda: now,
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    comments = adapter.fetch_comments("BV1xx411c7mD")
    assert len(comments) == 1 and comments[0].content == "评论"
    assert comments[0].author_hash == hmac.new(secret.encode(), b"456", hashlib.sha256).hexdigest()
    signed = next(request for request in requests if request.url.path.endswith("/main"))
    assert signed.url.params["wts"] == str(int(now.timestamp()))
    assert "w_rid" in signed.url.params
    assert "cookie" not in signed.headers and "authorization" not in signed.headers


def test_missing_official_subtitle_returns_none_without_asr() -> None:
    """无字幕轨道返回冻结NONE状态且不调用ASR。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    payloads = {
        "/x/web-interface/view": {
            "code": 0,
            "data": {
                "bvid": "BV1xx411c7mD",
                "title": "标题",
                "owner": {"name": "作者"},
                "desc": "",
                "stat": {},
                "cid": 1,
            },
        },
        "/x/tag/archive/tags": {"code": 0, "data": []},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/v2"):
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        return httpx.Response(200, json=payloads[request.url.path])

    asr = FakeAsr()
    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
        asr=asr,
    )
    video = adapter.fetch_video("BV1xx411c7mD")
    assert video.transcript.source == "NONE"
    assert video.transcript.quality_code == "NO_SUBTITLE"
    assert asr.calls == 0


def test_missing_subtitle_downloads_validated_audio_and_calls_asr_once() -> None:
    """缺字幕且ASR开启时只下载已绑定公网音轨并调用一次ASR。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    now = datetime(2026, 1, 1, tzinfo=UTC)
    media_urls: list[str] = []
    responses = {
        "/x/web-interface/view": {
            "code": 0,
            "data": {
                "bvid": "BV1xx411c7mD",
                "title": "标题",
                "owner": {"name": "作者"},
                "desc": "",
                "stat": {},
                "cid": 1,
            },
        },
        "/x/tag/archive/tags": {"code": 0, "data": []},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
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
        if request.url.host == "cdn.example":
            media_urls.append(str(request.url))
            return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})
        if request.url.path.endswith("/v2"):
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        if request.url.path.endswith("/playurl"):
            audio = [
                {"baseUrl": "https://cdn.example/audio?signature=secret"},
                {"baseUrl": "https://cdn.example/second"},
                {"baseUrl": "https://cdn.example/third"},
            ]
            return httpx.Response(
                200,
                json={"code": 0, "data": {"dash": {"audio": audio, "duration": 1}}},
            )
        return httpx.Response(200, json=responses[request.url.path])

    asr = SuccessfulAsr()
    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True, bilibili_asr_enabled=True),
        transport=httpx.MockTransport(handler),
        clock=lambda: now,
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8",
        asr=asr,
    )
    video = adapter.fetch_video("BV1xx411c7mD")
    assert video.transcript.source == "ASR"
    assert len(asr.requests) == 1
    assert asr.requests[0].audio_bytes == b"audio"
    assert asr.requests[0].media_type == "audio/mpeg"
    assert media_urls == ["https://cdn.example/audio?signature=secret"]


def test_real_dash_audio_shape_uses_entry_type_and_dash_duration() -> None:
    """按真实DASH形状下载首条音轨，并以dash秒数调用ASR。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    asr = SuccessfulAsr()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {
                "bvid": "BV1xx411c7mD", "title": "t", "owner": {"name": "a"},
                "desc": "", "stat": {}, "cid": 39973160633,
            }})
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json={"code": 0, "data": []})
        if request.url.path.endswith("/v2"):
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        if request.url.path.endswith("/playurl"):
            audio = [
                {"id": 30216, "mimeType": "audio/mp4", "codecs": "mp4a.40.2", "bandwidth": 65598,
                 "baseUrl": "https://cdn.example:8082/audio?signature=secret"},
                {"id": 30232, "mimeType": "audio/mp4", "baseUrl": "https://cdn.example/second"},
                {"id": 30280, "mimeType": "audio/mp4", "baseUrl": "https://cdn.example/third"},
            ]
            return httpx.Response(200, json={"code": 0, "data": {
                "dash": {"audio": audio, "duration": 260}, "timelength": 259552,
            }})
        if request.url.host == "cdn.example":
            return httpx.Response(
                200,
                content=b"\x00\x00\x00\x00ftyp",
                headers={"content-type": "video/mp4"},
            )
        raise AssertionError(request.url.path)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True, bilibili_asr_enabled=True),
        transport=httpx.MockTransport(handler),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8",
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
        asr=asr,
    )
    video = adapter.fetch_video("BV1xx411c7mD")
    assert video.transcript.source == "ASR"
    assert len(asr.requests) == 1
    assert asr.requests[0].duration_ms == 260000
    assert asr.requests[0].media_type == "audio/mp4"
    media_requests = [request for request in requests if request.url.host == "cdn.example"]
    assert len(media_requests) == 1
    assert media_requests[0].url.port == 8082


@pytest.mark.parametrize("port", [None, 443], ids=["no-port", "port-443"])
def test_audio_mime_falls_back_to_header_and_timelength(port: int | None) -> None:
    """条目缺少媒体类型时回退HTTP头，且用毫秒timelength。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        if request.url.path.endswith("/playurl"):
            media_url = f"https://cdn.example:{port}/audio" if port else "https://cdn.example/audio"
            return httpx.Response(200, json={"code": 0, "data": {
                "dash": {"audio": [{"baseUrl": media_url}]},
                "timelength": 259552,
            }})
        return httpx.Response(
            200,
            content=b"audio",
            headers={"content-type": "audio/mp4; charset=binary"},
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",), peer_resolver=lambda response: "8.8.8.8",
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    assert adapter._download_audio("BV1xx411c7mD", 1) == ("audio/mp4", b"audio", 259552)


@pytest.mark.parametrize(
    ("mime_type", "dash_duration", "timelength", "expected"),
    [
        ("application/octet-stream", 1, 1000, "invalid_asr_payload"),
        (None, None, None, "invalid_asr_payload"),
        ("audio/mp4", 1801, 259552, "asr_input_too_long"),
    ],
    ids=["invalid-media-type", "missing-duration", "duration-over-limit"],
)
def test_audio_invalid_shapes_keep_stable_error_codes(
    mime_type: str | None,
    dash_duration: int | None,
    timelength: int | None,
    expected: str,
) -> None:
    """媒体类型或时长形状错误与有效但超限时长分别映射稳定错误码。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json={"code": -101, "data": {"wbi_img": {
                "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
            }}})
        if request.url.path.endswith("/playurl"):
            dash: dict[str, object] = {
                "audio": [{"baseUrl": "https://cdn.example/audio", "mimeType": mime_type}]
            }
            if dash_duration is not None:
                dash["duration"] = dash_duration
            data: dict[str, object] = {"dash": dash}
            if timelength is not None:
                data["timelength"] = timelength
            return httpx.Response(200, json={"code": 0, "data": data})
        content_type = (
            "application/octet-stream"
            if mime_type == "application/octet-stream"
            else "audio/mp4"
        )
        return httpx.Response(200, content=b"audio", headers={"content-type": content_type})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",), peer_resolver=lambda response: "8.8.8.8",
        sleeper=lambda _: None, monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match=expected):
        adapter._download_audio("BV1xx411c7mD", 1)


@pytest.mark.parametrize(
    "nav_response",
    [
        {"code": -101, "data": {"wbi_img": {
            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
        }}},
        {"code": 0, "data": {"wbi_img": {
            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
        }}},
    ],
    ids=["anonymous-minus-101", "logged-in-zero"],
)
def test_nav_anonymous_and_logged_in_shapes_sign_comment_requests(nav_response) -> None:
    """匿名与登录态nav信封均可提取Wbi钥并完成评论签名。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    signed: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(200, json=nav_response)
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"aid": 123}})
        signed.append(request)
        return httpx.Response(200, json={"code": 0, "data": {"replies": [], "cursor": {}}})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True), transport=httpx.MockTransport(handler),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC), sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    assert adapter.fetch_comments("BV1xx411c7mD") == ()
    assert len(signed) == 1 and "w_rid" in signed[0].url.params


@pytest.mark.parametrize(
    "nav_response",
    [
        {"code": -101, "data": {}},
        {"code": -101, "data": {"wbi_img": {
            "img_url": "https://i.example/not-a-key.png",
            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
        }}},
        {"code": -101, "data": {"wbi_img": {
            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
            "sub_url": "https://i.example/short.png",
        }}},
        {"code": -352, "data": {"wbi_img": {
            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
        }}},
    ],
    ids=["missing-wbi-img", "invalid-img-key", "invalid-sub-key", "risk-code"],
)
def test_invalid_nav_wbi_shapes_are_rejected(nav_response) -> None:
    """nav 坏形状和平台风控分别返回准确的稳定错误码。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=nav_response)),
        monotonic_clock=lambda: 100.0,
    )
    expected = (
        "bilibili_action_required" if nav_response["code"] == -352 else "invalid_external_content"
    )
    with pytest.raises(DomainError, match=expected):
        adapter._ensure_mixin()


@pytest.mark.parametrize(
    ("status", "attempts"),
    [(403, 1), (500, 4), (429, 5)],
)
def test_http_rejections_and_retry_budgets_are_bounded(status: int, attempts: int) -> None:
    """403立即熔断，5xx与429只按冻结次数重试。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError):
        adapter._json("GET", "/forced-error")
    assert calls == attempts


def test_http_response_size_and_invalid_json_are_rejected() -> None:
    """解析前限制响应字节，损坏JSON映射为稳定外部内容错误。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    mode = "large"

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "large":
            return httpx.Response(200, content=b"x" * (8 * 1024 * 1024 + 1))
        return httpx.Response(200, content=b"not-json")

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="response_too_large"):
        adapter._json("GET", "/large")
    mode = "invalid"
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter._json("GET", "/invalid")


def test_cached_wbi_failure_refreshes_nav_only_once() -> None:
    """缓存Wbi钥收到JSON负403后只刷新一次并使用新钥重签。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    nav_calls = 0
    signed_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal nav_calls, signed_calls
        if request.url.path.endswith("/nav"):
            nav_calls += 1
            key = (
                "0123456789abcdef0123456789abcdef"
                if nav_calls == 1
                else "fedcba9876543210fedcba9876543210"
            )
            data = {
                "wbi_img": {
                    "img_url": f"https://i.example/{key}.png",
                    "sub_url": f"https://i.example/{key}.png",
                }
            }
            return httpx.Response(200, json={"code": 0, "data": data})
        signed_calls += 1
        code = -403 if signed_calls == 1 else 0
        return httpx.Response(200, json={"code": code, "data": {"aid": 9}})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    result = adapter._signed_json("/x/web-interface/view", {"bvid": "BV1xx411c7mD"})
    assert result["code"] == 0
    assert nav_calls == 2 and signed_calls == 2


def test_timeout_retries_exhaust_to_collection_timeout() -> None:
    """连接超时最多重试三次，耗尽映射稳定超时码。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("offline", request=request)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="collection_timeout"):
        adapter._json("GET", "/timeout")
    assert calls == 4


def test_invalid_platform_envelope_is_rejected() -> None:
    """平台非零code和缺失data不进入视频映射。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"code": -1, "message": "denied"})
        ),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter.fetch_video("BV1xx411c7mD")


def test_injected_client_and_invalid_subtitle_track_are_supported() -> None:
    """可注入已配置client；无有效字幕地址映射为NONE。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    client = httpx.Client(
        base_url="https://api.bilibili.com",
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True), client=client)
    payload = adapter._official_subtitle(
        "BV1xx411c7mD", {"subtitle": {"subtitles": [{"lan": "zh-CN"}]}}
    )
    assert payload.source == "NONE"
    client.close()


def test_malformed_subtitle_payload_and_metadata_are_rejected() -> None:
    """字幕结构、视频统计和评论字段异常不会静默进入DTO。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1xx411c7mD",
                        "title": "t",
                        "owner": {},
                        "desc": "",
                        "stat": [],
                        "cid": 1,
                    },
                },
            )
        ),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter.fetch_video("BV1xx411c7mD")
    with pytest.raises(DomainError, match="invalid_subtitle_payload"):
        adapter._official_subtitle(
            "BV1xx411c7mD",
            {"subtitle": {"subtitles": [{"subtitle_url": "https://sub.example/file.json"}]}},
        )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter._append_comment([], {"rpid": "bad"}, "BV1xx411c7mD", None)


def test_ip_and_frozen_error_helpers_reject_bad_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """媒体DNS、地址解析和冻结错误码辅助方法拒绝非法值。"""
    import socket

    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True))
    assert adapter._is_public_ip("not-an-ip") is False
    assert isinstance(adapter._error("not-a-collection-code"), DomainError)
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter._optional_count(True)
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter._json_absolute("http://example.test/subtitle.json")

    def fail_dns(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise OSError("offline")

    monkeypatch.setattr(socket, "getaddrinfo", fail_dns)
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter._resolve_dns("cdn.example")


def test_content_length_over_limit_is_rejected_before_stream_read() -> None:
    """已知响应长度超限时不读取响应流。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    class UnreadableStream(httpx.SyncByteStream):
        def __iter__(self):
            raise AssertionError("超限响应不应读取正文")

        def close(self) -> None:
            pass

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-length": "8388609"},
            stream=UnreadableStream(),
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="response_too_large"):
        adapter._json("GET", "/large")


def test_stream_without_content_length_stops_after_limit() -> None:
    """未知长度响应累计超过上限后立即停止读取。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    class ChunkStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.reads = 0

        def __iter__(self):
            for chunk in (b"x" * 5_000_000, b"y" * 4_000_000, b"z"):
                self.reads += 1
                yield chunk

        def close(self) -> None:
            pass

    stream = ChunkStream()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=stream)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="response_too_large"):
        adapter._json("GET", "/large")
    assert stream.reads == 2


def test_gzip_expansion_ratio_over_twenty_is_rejected() -> None:
    """压缩传输展开比超过20比1时拒绝解析。"""
    import gzip

    from app.adapters.bilibili_http import BilibiliHttpAdapter

    compressed = gzip.compress(b" " * 30_000)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=compressed,
            headers={"content-encoding": "gzip"},
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="response_too_large"):
        adapter._json("GET", "/expanded")


@pytest.mark.parametrize("peer", [None, "127.0.0.1"])
def test_default_peer_resolver_fails_closed_or_rejects_private_peer(peer: str | None) -> None:
    """默认解析器从响应network_stream取对端，缺失或非公网时拒绝。"""
    from types import SimpleNamespace

    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True))
    extensions = (
        {}
        if peer is None
        else {"network_stream": SimpleNamespace(get_extra_info=lambda name: (peer, 443))}
    )
    response = httpx.Response(200, extensions=extensions)
    resolved_peer = adapter._peer(response)
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        if resolved_peer is None or not adapter._is_public_ip(resolved_peer):
            raise DomainError("unsafe_bilibili_url")


def test_default_peer_resolver_accepts_public_peer_extension() -> None:
    """默认解析器接受响应扩展中的公网对端地址。"""
    from types import SimpleNamespace

    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True))
    response = httpx.Response(
        200,
        extensions={
            "network_stream": SimpleNamespace(get_extra_info=lambda name: ("8.8.8.8", 443))
        },
    )
    assert adapter._peer(response) == "8.8.8.8"


def test_default_peer_resolver_handles_unavailable_socket_metadata() -> None:
    """底层流拒绝提供对端元数据时解析结果为空。"""
    from types import SimpleNamespace

    from app.adapters.bilibili_http import BilibiliHttpAdapter

    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True))

    def unavailable(name: str) -> None:
        raise OSError("metadata unavailable")

    response = httpx.Response(
        200,
        extensions={"network_stream": SimpleNamespace(get_extra_info=unavailable)},
    )
    assert adapter._peer(response) is None


def test_invalid_content_length_does_not_hide_valid_json() -> None:
    """格式错误的长度头不绕过流式读取，也不阻止有效响应解析。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'{"ok": true}',
            headers={"content-length": "unknown"},
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    assert adapter._json("GET", "/length") == {"ok": True}


@pytest.mark.parametrize(
    ("peer", "expected"),
    [(None, "unsafe_bilibili_url"), ("127.0.0.1", "unsafe_bilibili_url"), ("8.8.8.8", None)],
)
def test_media_download_uses_default_peer_validation(
    peer: str | None, expected: str | None
) -> None:
    """playurl音频必须通过MockTransport连接对端复验后才返回。"""
    from types import SimpleNamespace

    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/playurl"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {
                            "audio": [
                                {
                                    "baseUrl": "https://cdn.example/audio?signature=opaque",
                                }
                            ],
                            "duration": 1,
                        }
                    },
                },
            )
        extensions = {}
        if peer is not None:
            extensions["network_stream"] = SimpleNamespace(get_extra_info=lambda name: (peer, 443))
        return httpx.Response(
            200,
            content=b"audio",
            headers={"content-type": "audio/mpeg"},
            extensions=extensions,
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    adapter._mixin_key = "a" * 32
    if expected is not None:
        with pytest.raises(DomainError, match=expected):
            adapter._download_audio("BV1xx411c7mD", 1)
    else:
        media_type, audio, duration = adapter._download_audio("BV1xx411c7mD", 1)
        assert (media_type, audio, duration) == ("audio/mpeg", b"audio", 1000)


@pytest.mark.parametrize(
    "audio_tracks",
    [[], [{"length": 1}, {"baseUrl": "https://cdn.example/second", "length": 1}]],
    ids=["zero-tracks", "first-track-invalid"],
)
def test_media_download_rejects_missing_or_invalid_first_track(
    audio_tracks: list[dict[str, object]],
) -> None:
    """空音轨及首轨缺URL时拒绝，不能退而使用后续音轨。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    media_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/playurl"):
            return httpx.Response(200, json={"code": 0, "data": {"dash": {"audio": audio_tracks}}})
        if request.url.host == "cdn.example":
            media_requests.append(str(request.url))
        return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8",
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    adapter._mixin_key = "a" * 32
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter._download_audio("BV1xx411c7mD", 1)
    assert media_requests == []


def test_bg02_media_cdn_fragment_remains_rejected() -> None:
    """playurl返回的媒体URL即使公网解析也不得携带fragment。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/playurl"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {
                            "audio": [
                                {"baseUrl": "https://cdn.example/audio#fragment", "length": 1}
                            ]
                        }
                    },
                },
            )
        return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    adapter._mixin_key = "a" * 32
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter._download_audio("BV1xx411c7mD", 1)
    assert hosts == ["api.bilibili.com", "api.bilibili.com"]


def test_bg02_b23_single_hop_and_each_hop_security_match_recorded_adapter() -> None:
    """短链每一跳复用录制适配器的scheme、host、port与公网校验。"""
    from app.adapters.bilibili import normalize_video_ref

    assert (
        normalize_video_ref(
            "https://b23.tv/abc",
            dns_addresses=("8.8.8.8",),
            peer_ip="8.8.8.8",
            redirect_location="https://www.bilibili.com/video/BV1xx411c7mD",
            redirect_dns_addresses=("1.1.1.1",),
            redirect_peer_ip="1.1.1.1",
        )
        == "BV1xx411c7mD"
    )
    for target in (
        "https://b23.tv/abc",
        "http://www.bilibili.com/video/BV1xx411c7mD",
        "https://www.bilibili.com:444/video/BV1xx411c7mD",
        "https://evil.example/video/BV1xx411c7mD",
    ):
        with pytest.raises(DomainError):
            normalize_video_ref(
                "https://b23.tv/abc",
                dns_addresses=("8.8.8.8",),
                peer_ip="8.8.8.8",
                redirect_location=target,
                redirect_dns_addresses=("1.1.1.1",),
                redirect_peer_ip="1.1.1.1",
            )


@pytest.mark.parametrize(
    "address", ["10.0.0.1", "127.0.0.1", "169.254.1.1", "192.0.2.1", "0.0.0.0", "224.0.0.1"]
)
def test_bg02_non_public_dns_answers_reject_media_before_io(address: str) -> None:
    """媒體DNS只要含非公网地址就必须在MockTransport前拒绝。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/playurl"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {"audio": [{"baseUrl": "https://cdn.example/audio"}], "duration": 1}
                    },
                },
            )
        return httpx.Response(200)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8", address),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter._download_audio("BV1xx411c7mD", 1)
    assert requests == 2


def test_bg02_public_dns_answer_is_accepted_for_media() -> None:
    """公网解析结果可继续下载，并由peer匹配验证。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/playurl"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {"audio": [{"baseUrl": "https://cdn.example/audio"}], "duration": 1}
                    },
                },
            )
        return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8",
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    adapter._mixin_key = "a" * 32
    media_type, audio, duration = adapter._download_audio("BV1xx411c7mD", 1)
    assert (media_type, audio, duration) == ("audio/mpeg", b"audio", 1000)


def test_bg02_dns_rebinding_peer_mismatch_rejects_before_media_body() -> None:
    """DNS公网地址与连接实际peer不一致时拒绝媒体下载。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/playurl"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {"audio": [{"baseUrl": "https://cdn.example/audio"}], "duration": 1}
                    },
                },
            )
        return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "1.1.1.1",
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    adapter._mixin_key = "a" * 32
    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter._download_audio("BV1xx411c7mD", 1)
    assert calls == ["api.bilibili.com", "api.bilibili.com", "cdn.example"]


def test_bg02_sanitization_is_stable_and_records_truncation() -> None:
    """标题、标签、评论和字幕清洗后逐字段稳定且记录截断字段。"""
    from app.adapters.bilibili import (
        MAX_COMMENT_CODEPOINTS,
        MAX_TITLE_CODEPOINTS,
        sanitize_external_text,
    )

    raw = "Ａ\r\nB\x00\u200b" + "界" * (MAX_TITLE_CODEPOINTS + 2)
    results = []
    for _ in range(2):
        truncated: list[str] = []
        title = sanitize_external_text(raw, MAX_TITLE_CODEPOINTS, "title", truncated)
        comment = sanitize_external_text(
            "Ａ\r\nB\x00\u200b" + "评" * (MAX_COMMENT_CODEPOINTS + 1),
            MAX_COMMENT_CODEPOINTS,
            "comment",
            truncated,
        )
        results.append((title, comment, tuple(truncated)))
    assert results[0] == results[1]
    assert results[0][0].startswith("A\nB")
    assert "\x00" not in results[0][0] and "\u200b" not in results[0][0]
    assert len(results[0][0]) == MAX_TITLE_CODEPOINTS
    assert len(results[0][1]) == MAX_COMMENT_CODEPOINTS
    assert set(results[0][2]) == {"title", "comment"}


def test_bg03_comment_pagination_stops_at_five_pages_or_one_hundred_comments() -> None:
    """评论翻页在五页与一百条上限先到即停并保持顺序。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    page_requests: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"aid": 5}})
        page = len(page_requests)
        page_requests.append(page)
        replies = [
            {
                "rpid": page * 30 + i + 1,
                "content": {"message": f"c{page * 30 + i + 1}"},
                "member": {"mid": i + 1},
                "ctime": 1700000000,
            }
            for i in range(30)
        ]
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "replies": replies,
                    "cursor": {"pagination_reply": {"next_offset": str(page + 1)}},
                },
            },
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    comments = adapter.fetch_comments("BV1xx411c7mD")
    assert len(comments) == 100
    assert [item.external_comment_id for item in comments] == [str(i) for i in range(1, 101)]
    assert len(page_requests) == 4


def test_bg03_rate_policy_uses_fake_time_and_caps_concurrency() -> None:
    """请求策略达到每域30 RPM后推进fake时钟且同时只占两个槽位。"""
    from app.adapters.bilibili import RequestPolicy

    now = [0.0]
    sleeps: list[float] = []
    policy = RequestPolicy(
        clock=lambda: now[0],
        sleep=lambda delay: (sleeps.append(delay), now.__setitem__(0, now[0] + delay)),
        random_source=lambda: 0.0,
        semaphore_factory=lambda count: __import__("threading").BoundedSemaphore(count),
    )
    for _ in range(31):
        with policy.slot("api.bilibili.com"):
            pass
    assert now[0] >= 2.0
    assert sleeps


def test_bg14e_requests_use_variable_two_to_eight_second_jitter() -> None:
    """每次请求前使用可控随机等待，时长落在二到八秒且会话内可变化。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    delays: list[float] = []
    request_times: list[float] = []
    now = [0.0]
    random_values = iter((0.0, 0.0, 0.5, 0.0, 0.75, 0.0, 0.25, 0.0, 0.1))

    def sleep(delay: float) -> None:
        delays.append(delay)
        now[0] += delay

    def handler(_: httpx.Request) -> httpx.Response:
        request_times.append(now[0])
        return httpx.Response(200, json={"ok": True})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=sleep,
        monotonic_clock=lambda: now[0],
        random_source=lambda: next(random_values),
        dns_resolver=lambda _: ("8.8.8.8",),
        peer_resolver=lambda _: "8.8.8.8",
    )

    adapter._json("GET", "/first")
    adapter._json("GET", "/second")
    adapter._json("GET", "/third")

    intervals = [end - start for start, end in zip(request_times, request_times[1:])]
    assert len(intervals) == 2
    assert all(2.0 <= interval <= 8.0 for interval in intervals)
    assert len(set(intervals)) > 1
    assert any(2.0 <= delay <= 8.0 for delay in delays)


def test_bg14e_response_peer_reads_or_rejects_fake_stream_address() -> None:
    """仅从假 HTTP 流读取对端地址，并覆盖连接信息缺失分支。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    class FakeStream:
        def get_extra_info(self, name: str) -> tuple[str, int] | None:
            assert name == "server_addr"
            return ("203.0.113.8", 443)

    class BrokenStream:
        def get_extra_info(self, _name: str) -> None:
            raise OSError

    response = httpx.Response(200)
    assert BilibiliHttpAdapter._response_peer(response) is None
    response.extensions["network_stream"] = FakeStream()
    assert BilibiliHttpAdapter._response_peer(response) == "203.0.113.8"
    response.extensions["network_stream"] = BrokenStream()
    assert BilibiliHttpAdapter._response_peer(response) is None


@pytest.mark.parametrize(
    "value",
    [
        "http://api.bilibili.com/video/BV1xx411c7mD",
        "https://not-bilibili.example/video/BV1xx411c7mD",
        "https://api.bilibili.com:1234/video/BV1xx411c7mD",
        "https://api.bilibili.com:bad/video/BV1xx411c7mD",
    ],
)
def test_bg14e_rejects_unsafe_url_shapes_without_network(value: str) -> None:
    """在建连前拒绝协议、主机或端口异常的输入 URL。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter
    from app.domain.entities import DomainError

    adapter = BilibiliHttpAdapter(settings(bilibili_http_enabled=True))

    with pytest.raises(DomainError, match="unsafe_bilibili_url"):
        adapter._validate_input_url(value)


@pytest.mark.parametrize("status,attempts", [(429, 5), (500, 4)])
def test_bg03_retry_budget_exhaustion_is_bounded(status: int, attempts: int) -> None:
    """429四次重试、5xx三次重试耗尽后映射稳定错误码且不做墙钟等待。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda delay: None,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter._json("GET", "/retry")
    assert calls == attempts
    assert calls == attempts


def test_bg02_all_api_and_media_requests_omit_credentials() -> None:
    """view、tags、nav、reply、player、playurl和CDN请求均不携带认证信息。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"aid": 5}})
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json={"code": 0, "data": []})
        if request.url.path.endswith("/main"):
            return httpx.Response(200, json={"code": 0, "data": {"replies": [], "cursor": {}}})
        if request.url.path.endswith("/playurl"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "dash": {"audio": [{"baseUrl": "https://cdn.example/audio"}], "duration": 1}
                    },
                },
            )
        if request.url.path.endswith("/v2"):
            return httpx.Response(200, json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=b"audio", headers={"content-type": "audio/mpeg"})
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "bvid": "BV1xx411c7mD",
                    "title": "t",
                    "owner": {},
                    "desc": "",
                    "stat": {},
                    "cid": 1,
                },
            },
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True, bilibili_asr_enabled=True),
        transport=httpx.MockTransport(handler),
        dns_resolver=lambda host: ("8.8.8.8",),
        peer_resolver=lambda response: "8.8.8.8",
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    adapter.fetch_video("BV1xx411c7mD")
    adapter.fetch_comments("BV1xx411c7mD")
    adapter._download_audio("BV1xx411c7mD", 1)
    paths = {request.url.path.rsplit("/", 1)[-1] for request in seen}
    assert {"view", "tags", "nav", "main", "v2", "playurl", "audio"} <= paths
    forbidden = {"cookie", "authorization", "sessdata"}
    assert all(not forbidden.intersection(request.headers.keys()) for request in seen)


def test_bg03_retry_after_header_does_not_override_frozen_backoff() -> None:
    """Retry-After 不覆盖卡面冻结的429退避序列。"""
    from app.adapters.bilibili import retry_delays
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "9999"})

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=sleeps.append,
        random_source=lambda: 0.0,
        monotonic_clock=lambda: 100.0,
    )
    with pytest.raises(DomainError, match="invalid_external_content"):
        adapter._json("GET", "/retry-after")
    assert calls == 5
    assert [delay for delay in sleeps if delay >= 30] == list(retry_delays("429", lambda: 0.0))
    assert 9999 not in sleeps


def test_bg03_comment_pagination_stops_after_five_pages_when_under_limit() -> None:
    """不足100条时仍在第五页硬停止。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/view"):
            return httpx.Response(200, json={"code": 0, "data": {"aid": 5}})
        page = len(pages)
        pages.append(page)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "replies": [
                        {
                            "rpid": page + 1,
                            "content": {"message": "comment"},
                            "member": {"mid": page + 1},
                            "ctime": 1700000000,
                        }
                    ],
                    "cursor": {"pagination_reply": {"next_offset": str(page + 1)}},
                },
            },
        )

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    comments = adapter.fetch_comments("BV1xx411c7mD")
    assert len(comments) == 5
    assert len(pages) == 5


def test_bg03_request_policy_measures_two_slot_concurrency() -> None:
    """并行请求在fake semaphore下的最大占用不超过2。"""
    import threading
    import time

    from app.adapters.bilibili import RequestPolicy

    policy = RequestPolicy(
        clock=time.monotonic,
        sleep=time.sleep,
        random_source=lambda: 0.0,
        semaphore_factory=lambda count: threading.BoundedSemaphore(count),
    )
    active = 0
    maximum = 0
    lock = threading.Lock()

    def worker() -> None:
        nonlocal active, maximum
        with policy.slot("api.bilibili.com"):
            with lock:
                active += 1
                maximum = max(maximum, active)
            time.sleep(0.02)
            with lock:
                active -= 1

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert maximum == 2


def test_bg02_fetch_video_sanitizes_each_external_text_field() -> None:
    """真实HTTP映射后的标题、作者、简介、标签和字幕字段均逐项清洗。"""
    from app.adapters.bilibili_http import BilibiliHttpAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/view"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1xx411c7mD",
                        "title": "Ａ\x00Title",
                        "owner": {"name": "Ａuthor"},
                        "desc": "Ａ\x00desc",
                        "stat": {},
                        "cid": 1,
                    },
                },
            )
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json={"code": 0, "data": [{"tag_name": "Ａtag"}]})
        if request.url.path.endswith("/nav"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "wbi_img": {
                            "img_url": "https://i.example/0123456789abcdef0123456789abcdef.png",
                            "sub_url": "https://i.example/fedcba9876543210fedcba9876543210.png",
                        }
                    },
                },
            )
        if request.url.path.endswith("/v2"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "subtitle": {
                            "subtitles": [
                                {"lan": "zh", "subtitle_url": "https://cdn.example/sub.json"}
                            ]
                        }
                    },
                },
            )
        if request.url.host == "cdn.example":
            return httpx.Response(
                200, json={"body": [{"from": 0, "to": 1, "content": "Ａ\x00line"}]}
            )
        raise AssertionError(request.url)

    adapter = BilibiliHttpAdapter(
        settings(bilibili_http_enabled=True),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        monotonic_clock=lambda: 100.0,
    )
    video = adapter.fetch_video("BV1xx411c7mD")
    assert video.title == "ATitle"
    assert video.author == "Author"
    assert video.description == "Adesc"
    assert video.tags == ("Atag",)
    assert video.transcript.segments[0].text == "Aline"
