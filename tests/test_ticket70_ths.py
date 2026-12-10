"""票 70 回归：同花顺 Provider——浏览器降级、cookie 预热、失败分类、可选依赖隔离。"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from quant.data.social import TaogubaProvider, build_providers
from quant.data.social.providers.ths import ThsProvider
from quant.data.social.transport import ParseError, TransportError

SHANGHAI = ZoneInfo("Asia/Shanghai")
FIXTURES = Path(__file__).parent / "social" / "fixtures"
SINCE = datetime(2026, 11, 1, tzinfo=SHANGHAI)
UNTIL = datetime(2026, 11, 28, tzinfo=SHANGHAI)


def _fx(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


class FakeBrowser:
    """浏览器后端替身：记录预热次数，可注入异常模拟 Playwright 缺失。"""

    def __init__(self, body: bytes, *, unavailable: bool = False) -> None:
        self.body = body
        self.unavailable = unavailable
        self.prewarms = 0
        self.urls: list[str] = []

    def get(self, url, *, headers=None, timeout: float = 10.0) -> bytes:
        self.urls.append(url)
        if self.unavailable:
            raise TransportError("Playwright 未安装", kind="browser_unavailable")
        return self.body

    def session_cookies(self) -> dict[str, str]:
        return {"v": "fake-hexin-v"}

    def prewarm(self, url: str = "") -> dict[str, str]:
        self.prewarms += 1
        return {"v": "refreshed"}


class FakeHttp:
    def __init__(self, body: bytes = b"", *, error: Exception | None = None) -> None:
        self.body = body
        self.error = error
        self.calls = 0
        self.cookies: dict[str, str] = {}

    def get(self, url, *, headers=None, timeout: float = 10.0) -> bytes:
        self.calls += 1
        if self.error is not None:
            error, self.error = self.error, None  # 预热后重试放行
            raise error
        return self.body

    def set_cookies(self, cookies: dict[str, str]) -> None:
        self.cookies.update(cookies)


def _provider(**kwargs) -> ThsProvider:
    return ThsProvider(qps=1000, **kwargs)  # 测试里限速不产生真实等待


# ---------------------------------------------------------------- DOM 兜底路径


def test_dom_fallback_parses_rendered_post_list() -> None:
    browser = FakeBrowser(_fx("ths_guba_rendered.html"))
    provider = _provider(browser=browser, http=FakeHttp())
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "ok"
    assert len(outcome.items) == 2
    first = outcome.items[0]
    assert first.platform == "ths"
    assert first.post_id == "THS1001"
    assert first.author_id == "U9001"
    assert first.author_name == "价值投资者"
    assert first.title == "平安银行三季报点评"
    assert first.view_count == 218
    assert first.symbol == "000001.SZ"
    assert "guba/000001" in browser.urls[0]


def test_dom_shell_without_posts_is_empty_not_failed() -> None:
    provider = _provider(browser=FakeBrowser(_fx("ths_guba_shell.html")), http=FakeHttp())
    outcome = provider.discover("000001.SZ", pages=1)
    assert outcome.status == "empty"


def test_dom_structure_change_is_parse_failure() -> None:
    provider = _provider(browser=FakeBrowser("<html>完全改版</html>".encode()), http=FakeHttp())
    outcome = provider.discover("000001.SZ", pages=1)
    assert outcome.status == "failed"
    assert outcome.error_kind == "parse"


def test_browser_unavailable_is_tagged_and_does_not_affect_taoguba() -> None:
    provider = _provider(browser=FakeBrowser(b"", unavailable=True), http=FakeHttp())
    outcome = provider.discover("000001.SZ", pages=1)
    assert outcome.status == "failed"
    assert outcome.error_kind == "browser_unavailable"
    # 可选依赖缺失不能拖挂另一个平台
    settings = type("S", (), {"social_platforms": ["taoguba"]})()
    assert len(build_providers(settings)) == 1


# ---------------------------------------------------------------- 快路径与降级


def test_fast_path_parses_json_when_configured() -> None:
    provider = _provider(
        api_url="http://t.10jqka.com.cn/newcircle/post/getPostList/",
        http=FakeHttp(_fx("ths_post_list.json")),
        browser=FakeBrowser(b""),
    )
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "ok"
    assert {p.post_id for p in outcome.items} == {"THS2001", "THS2002"}
    assert all(p.platform == "ths" for p in outcome.items)


def test_fast_path_failure_falls_back_to_browser() -> None:
    http = FakeHttp(_fx("ths_post_list.json"), error=TransportError("404", kind="network"))
    browser = FakeBrowser(_fx("ths_guba_rendered.html"))
    provider = _provider(
        api_url="http://t.10jqka.com.cn/newcircle/post/getPostList/",
        http=http,
        browser=browser,
    )
    outcome = provider.discover("000001.SZ", pages=1)
    assert outcome.status == "ok"
    assert browser.urls, "快路径失败必须自动回落浏览器"


def test_blocked_triggers_cookie_prewarm_then_retry() -> None:
    http = FakeHttp(_fx("ths_post_list.json"), error=TransportError("403", kind="blocked"))
    browser = FakeBrowser(_fx("ths_guba_rendered.html"))
    provider = _provider(
        api_url="http://t.10jqka.com.cn/newcircle/post/getPostList/",
        http=http,
        browser=browser,
    )
    provider.discover("000001.SZ", pages=1)
    assert browser.prewarms >= 1
    assert http.cookies.get("v") == "refreshed"


# ---------------------------------------------------------------- 限速与工厂


def test_default_qps_is_conservative() -> None:
    provider = ThsProvider(browser=FakeBrowser(b""), http=FakeHttp())
    assert provider.limiter.interval == pytest.approx(5.0)


def test_build_providers_includes_ths() -> None:
    settings = type("S", (), {"social_platforms": ["taoguba", "ths"]})()
    names = [p.platform for p in build_providers(settings)]
    assert names == ["taoguba", "ths"]


def test_parse_error_is_distinct_from_network_error() -> None:
    assert ParseError("改版").args[0] == "改版"
    assert TransportError("429", kind="blocked").kind == "blocked"


def test_out_of_window_posts_are_filtered() -> None:
    provider = _provider(browser=FakeBrowser(_fx("ths_guba_rendered.html")), http=FakeHttp())
    outcome = provider.discover(
        "000001.SZ", pages=1, since=UNTIL + timedelta(days=1), until=UNTIL + timedelta(days=2)
    )
    assert outcome.status == "empty"


def test_taoguba_provider_still_available() -> None:
    assert TaogubaProvider().platform == "taoguba"


# ---------------------------------------------------------------- 热榜/评论/话题公开接口

import json  # noqa: E402

POST_TS = int(datetime(2026, 11, 26, 10, 0, tzinfo=SHANGHAI).timestamp())
COMMENT_TS = POST_TS + 600

FORUM_INDEX = {
    "status_code": 0,
    "data": {
        "forum": {"market_id": 17, "name": "克来机电吧"},
        "function_configs": {
            "related_scenes": [
                {
                    "scene_code": "robot",
                    "scene_market": 17,
                    "scene_name": "机器人概念",
                    "talk_num": 1234,
                }
            ]
        },
        "components": {
            "tab_configs": [
                {
                    "components": [
                        {
                            "data": {
                                "vote_detail": {
                                    "title": "下周怎么走",
                                    "total_count": 88,
                                    "option_list": [
                                        {"content": "涨", "vote_count": 60},
                                        {"content": "跌", "vote_count": 28},
                                    ],
                                }
                            }
                        }
                    ]
                }
            ]
        },
        "sentiment_indicators": {"bull_strength": 0.62, "rank_delta": 3},
    },
}

HOT_FEED = {
    "status_code": 0,
    "data": {
        "feed": [
            {
                "info": {
                    "id": "P1",
                    "jump_url": "https://t.10jqka.com.cn/post/P1",
                    "ctime": POST_TS * 1000,
                },
                "author": {"id": "U1", "name": "龙头战法"},
                "stat": {"comment_num": 12, "like_num": 5},
                "abstract": {"content": "克来机电<br />机器人方向继续看好"},
            },
            {
                "info": {"id": "P2", "ctime": (POST_TS - 3600) * 1000},
                "author": {"id": "U2", "name": "小明"},
                "stat": {"comment_num": 3},
                "abstract": {"content": "今天放量了"},
                "comment": {
                    "comments": [
                        {"uid": "U9", "nickname": "路人", "content": "量能确实起来了<br>看明天"}
                    ]
                },
            },
        ]
    },
}

COMMENTS = {
    "status_code": 0,
    "data": {
        "comments": [
            {
                "id": "C1",
                "content": "同意",
                "uid": "U2",
                "ctime": COMMENT_TS,
                "reply_num": 1,
                "from_user": {"uid": "U2", "nickname": "小散"},
            },
            {
                "id": "C2",
                "content": "我不同意",
                "root_id": "C1",
                "uid": "U3",
                "ctime": COMMENT_TS - 60,
                "from_user": {"uid": "U3", "nickname": "老韭菜", "is_article_author": True},
            },
        ]
    },
}


class RoutedHttp:
    """按 URL 片段路由 JSON；未命中或 error_on 命中时抛 TransportError。"""

    def __init__(self, *, fail: set[str] | None = None) -> None:
        self.fail = fail or set()
        self.calls: list[str] = []

    def get(self, url, *, headers=None, timeout: float = 10.0) -> bytes:
        self.calls.append(url)
        if any(fragment in url for fragment in self.fail):
            raise TransportError("503", kind="network")
        if "forum/v2/index" in url:
            return json.dumps(FORUM_INDEX).encode()
        if "hot_feed" in url:
            return json.dumps(HOT_FEED).encode()
        if "comment/v3/list" in url:
            return json.dumps(COMMENTS).encode()
        raise TransportError("404", kind="network")

    def set_cookies(self, cookies: dict[str, str]) -> None:
        pass


TAGGED_FEED = {
    "status_code": 0,
    "data": {
        "feed": [
            {
                "info": {
                    "id": "P9",
                    "jump_url": "https://c.10jqka.com.cn/m/post/discussDetail/?contentId=P9",
                    "ctime": POST_TS * 1000,
                },
                "author": {
                    "id": "U9",
                    "name": "重生之散户一哥",
                    "jump_url": (
                        "https://t.10jqka.com.cn/lgt/community/personal-homepage.html"
                        "?user_code=1179giyc4jr06d6785e69e"
                    ),
                },
                "stat": {"comment_num": 1},
                "abstract": {
                    "content": (
                        '<span data-hx-tag="stock">$华东重机(002685)$</span><br />'
                        " 11月27日复盘记录<br />正文 "
                        '<img class="emojiface" title="[色]" src="//i.thsi.cn/emoji/f4.png" />'
                        '<img src="//i.thsi.cn/img/body.jpg" />'
                    )
                },
            }
        ]
    },
}


class TaggedHttp(RoutedHttp):
    def get(self, url, *, headers=None, timeout: float = 10.0) -> bytes:
        if "hot_feed" in url:
            return json.dumps(TAGGED_FEED).encode()
        return super().get(url, headers=headers, timeout=timeout)


def test_hot_feed_derives_title_and_extracts_images() -> None:
    """标题跳过股票标签行；表情还原成文字，真实图片单独入 images。"""
    provider = _provider(http=TaggedHttp(), browser=FakeBrowser(b""))
    outcome = provider.discover("002685.SZ", pages=1, since=SINCE, until=UNTIL)
    post = outcome.items[0]

    assert post.title == "11月27日复盘记录"
    assert post.author_name == "重生之散户一哥"
    assert "[色]" in (post.body or "")
    assert post.images == ("https://i.thsi.cn/img/body.jpg",)
    assert post.author_profile_url == (
        "https://c.10jqka.com.cn/lgt/user_page/?user_code=1179giyc4jr06d6785e69e#/"
    )
    assert post.raw["author"]["name"] == "重生之散户一哥"


def test_hot_feed_author_profile_survives_known_posts() -> None:
    """帖子都已知时没有新帖，但作者主页仍要随热榜带回，用于纠正历史地址。"""
    provider = _provider(http=TaggedHttp(), browser=FakeBrowser(b""))
    outcome = provider.discover(
        "002685.SZ", pages=1, since=SINCE, until=UNTIL, known_post_ids=frozenset({"P9"})
    )

    assert outcome.status == "empty"
    assert outcome.items == ()
    assert outcome.authors[0].profile_url == (
        "https://c.10jqka.com.cn/lgt/user_page/?user_code=1179giyc4jr06d6785e69e#/"
    )


def test_hot_path_returns_posts_comments_and_topics() -> None:
    provider = _provider(http=RoutedHttp(), browser=FakeBrowser(b""))
    outcome = provider.discover("603960.SH", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "ok"
    assert [post.post_id for post in outcome.items] == ["P1", "P2"]
    first = outcome.items[0]
    assert first.hot_rank == 1
    assert first.body == "克来机电\n机器人方向继续看好"
    assert first.title == "克来机电"
    assert first.reply_count == 12
    assert len(outcome.comments) == 4  # 两帖各拉一次评论
    comment = outcome.comments[0]
    assert comment.comment_id == "C1"
    assert comment.author_name == "小散"
    assert outcome.comments[1].is_author_reply is True
    assert {topic.topic_type for topic in outcome.topics} == {"scene", "vote", "sentiment"}
    scene = next(topic for topic in outcome.topics if topic.topic_type == "scene")
    assert scene.talk_num == 1234


def test_hot_feed_failure_falls_back_to_dom() -> None:
    http = RoutedHttp(fail={"hot_feed"})
    browser = FakeBrowser(_fx("ths_guba_rendered.html"))
    provider = _provider(http=http, browser=browser)
    outcome = provider.discover("000001.SZ", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "ok"
    assert browser.urls, "热榜接口失败必须回落浏览器 DOM"


def test_comment_failure_falls_back_to_feed_preview() -> None:
    provider = _provider(http=RoutedHttp(fail={"comment/v3/list"}), browser=FakeBrowser(b""))
    outcome = provider.discover("603960.SH", pages=1, since=SINCE, until=UNTIL)
    assert outcome.status == "ok"
    assert len(outcome.items) == 2
    assert [c.author_name for c in outcome.comments] == ["路人"]
    assert "看明天" in outcome.comments[0].content
    assert outcome.comments[0].published_at is None
    assert outcome.topics, "评论失败不影响话题落库"
