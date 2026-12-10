"""票 67 回归：社区采集基座——离线 fixture 解析接缝。

接缝一（本文件）：`TaogubaProvider.discover` 经注入的 Transport 读取**录制的真实响应体**，
不触网。票 62 的测试先例同样用「录制响应体经 Transport 注入」，此处保持一致。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quant.data.social import (
    SOCIAL_PLATFORMS,
    SOCIAL_STATUSES,
    FetchOutcome,
    SocialPost,
    TaogubaProvider,
    dedupe_hash,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIXTURES = Path(__file__).parent / "social" / "fixtures"
SINCE = datetime(2026, 11, 1, tzinfo=SHANGHAI)
UNTIL = datetime(2026, 11, 28, tzinfo=SHANGHAI)


class FixtureTransport:
    """缝合点替身：按 URL 返回录制好的字节；记录请求过的 URL 供断言。"""

    def __init__(self, body: bytes, *, fail: Exception | None = None) -> None:
        self.body = body
        self.fail = fail
        self.urls: list[str] = []

    def get(self, url: str, *, headers=None, timeout: float = 10.0) -> bytes:
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return self.body


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _provider(
    body: bytes, *, fail: Exception | None = None, **kwargs
) -> tuple[TaogubaProvider, FixtureTransport]:
    transport = FixtureTransport(body, fail=fail)
    return TaogubaProvider(transport=transport, **kwargs), transport


# ---------------------------------------------------------------- 类型与去重口径


def test_derive_title_skips_stock_tags() -> None:
    from quant.data.social.base import derive_title, is_stock_tag_title

    assert is_stock_tag_title("$华东重机(002685)$")
    assert is_stock_tag_title("$华东重机(002685)$ $华胜天成(600410)$")
    assert not is_stock_tag_title("11月27日复盘记录")
    assert derive_title("$华东重机(002685)$ $华胜天成(600410)$\n为什么买华东？") == "为什么买华东？"
    assert derive_title("$华东重机(002685)$ 今日操作：梭哈") == "今日操作：梭哈"
    assert derive_title("") == ""


def test_social_post_rejects_unknown_platform() -> None:
    with pytest.raises(ValueError, match="平台"):
        SocialPost(
            platform="weibo",
            post_id="1",
            author_id="2",
            author_name="甲",
            title="标题",
            url="https://example.com/a/1",
            published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
            content_hash="x" * 64,
        )


def test_social_post_interprets_naive_datetime_as_shanghai() -> None:
    post = SocialPost(
        platform="taoguba",
        post_id="1",
        author_id="2",
        author_name="甲",
        title="标题",
        url="https://www.tgb.cn/a/1",
        published_at=datetime(2026, 11, 26, 9),
        content_hash="x" * 64,
    )
    assert post.published_at.tzinfo == SHANGHAI
    assert post.published_at.utcoffset() == timedelta(hours=8)


def test_dedupe_hash_depends_on_platform_and_post_id_only() -> None:
    def make(post_id: str, title: str) -> SocialPost:
        return SocialPost(
            platform="taoguba",
            post_id=post_id,
            author_id="2",
            author_name="甲",
            title=title,
            url=f"https://www.tgb.cn/a/{post_id}",
            published_at=datetime(2026, 11, 26, 9, tzinfo=SHANGHAI),
            content_hash="x" * 64,
        )

    assert dedupe_hash(make("1", "标题甲")) == dedupe_hash(make("1", "改过的标题"))
    assert dedupe_hash(make("1", "标题甲")) != dedupe_hash(make("2", "标题甲"))
    assert len(dedupe_hash(make("1", "标题甲"))) == 64
    assert set(SOCIAL_PLATFORMS) == {"taoguba", "ths"}
    assert set(SOCIAL_STATUSES) == {"ok", "empty", "failed", "skipped"}


def test_fetch_outcome_ok_without_items_becomes_empty() -> None:
    assert FetchOutcome(status="ok").status == "empty"
    assert FetchOutcome(status="ok", items=()).status == "empty"


# ---------------------------------------------------------------- 真实响应体解析


def test_taoguba_parses_recorded_quotes_page() -> None:
    provider, transport = _provider(_fixture("taoguba_quotes_sz000001.html"))
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)

    assert outcome.status == "ok"
    assert len(outcome.items) == 20
    assert "quotes/sz000001" in transport.urls[0]
    first = outcome.items[0]
    assert first.platform == "taoguba"
    assert first.author_id == "5052445"
    assert first.author_name == "中天戟"
    assert first.published_at.tzinfo is not None
    assert first.published_at.year == 2026
    assert "主力资金净流入" in (first.title or "")
    assert first.content_hash == dedupe_hash(first)
    assert "&nbsp;" not in (first.title or "")
    assert "<font" not in (first.body or "")
    assert first.images == ("https://image.tgb.cn/img/2026/11/26/8bysx63gobq2.jpg",)


def test_taoguba_builds_real_post_urls_by_rtype() -> None:
    provider, _ = _provider(_fixture("taoguba_quotes_sz000001.html"))
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    urls = {post.post_id: post.url for post in outcome.items}

    # rType='W' → 说说页，用 rID；rType='T' → 论坛帖，用 newTopicID 短码
    shuo = [post for post in outcome.items if post.raw.get("rType") == "W"]
    topic = [post for post in outcome.items if post.raw.get("rType") == "T"]
    assert shuo and topic
    assert any("shuo.tgb.cn/shuo/toViewShuo?shuoID=" in urls[p.post_id] for p in shuo)
    assert any("www.tgb.cn/a/" in urls[p.post_id] for p in topic)
    assert all(re.match(r"^https://", u) for u in urls.values())


def test_total_fans_num_zero_is_unknown_not_zero() -> None:
    """匿名访问下 totalFansNum 恒为 0；必须落 None，不能把大 V 当僵尸号。"""
    provider, _ = _provider(_fixture("taoguba_quotes_sz000001.html"))
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert all(post.author_fans is None for post in outcome.items)


def test_taoguba_filters_out_of_window_posts() -> None:
    provider, _ = _provider(_fixture("taoguba_quotes_sz000001.html"))
    outcome = provider.discover(
        "000001.SZ", pages=1, since=UNTIL + timedelta(days=1), until=UNTIL + timedelta(days=2)
    )
    assert outcome.status == "empty"
    assert outcome.items == ()


def test_empty_payload_is_empty_not_failed() -> None:
    provider, _ = _provider(_fixture("taoguba_quotes_empty.html"))
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "empty"
    assert outcome.error_kind is None


def test_changed_page_is_parse_failure_not_exception() -> None:
    provider, _ = _provider(_fixture("taoguba_quotes_changed.html"))
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "failed"
    assert outcome.error_kind == "parse"


def test_network_error_is_failed_and_tagged() -> None:
    from quant.data.social.transport import TransportError

    provider, _ = _provider(b"", fail=TransportError("超时", kind="network"))
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "failed"
    assert outcome.error_kind == "network"


def test_incremental_stop_skips_known_posts() -> None:
    provider, _ = _provider(_fixture("taoguba_quotes_sz000001.html"))
    all_ids = {post.post_id for post in provider.discover("000001.SZ", pages=1).items}
    outcome = provider.discover("000001.SZ", pages=3, known_post_ids=all_ids)
    assert outcome.items == ()
    assert outcome.status == "empty"
