"""票 72：博主时间线解析（离线录制响应，不触网）。"""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from quant.data.social.providers.taoguba import TaogubaProvider
from quant.data.social.providers.ths import ThsProvider
from quant.data.social.transport import ParseError

SHANGHAI = ZoneInfo("Asia/Shanghai")


class _FakeThsHttp:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[tuple[str, dict]] = []

    def post_json(self, url, payload, *, headers=None, timeout=None):
        self.calls.append((url, dict(payload)))
        return json.dumps(self.payload).encode()

    def get(self, *_args, **_kwargs):  # pragma: no cover - timeline 不应发 GET
        raise AssertionError("timeline 只应调用 POST 动态接口")


class _FakeGetTransport:
    def __init__(self, payload: dict | list) -> None:
        self.payload = payload
        self.calls: list[str] = []

    def get(self, url, *, headers=None, timeout=10.0):
        self.calls.append(url)
        return json.dumps(self.payload).encode()


class _FakeThsApi:
    """按 URL 片段路由响应；GET 走资料/反查，POST 走动态。"""

    def __init__(self, get_routes: dict[str, dict], post_payload: dict | None = None) -> None:
        self.get_routes = get_routes
        self.post_payload = post_payload or {"status_code": 0, "data": {"contents": []}}
        self.calls: list[tuple[str, str]] = []

    def get(self, url, *, headers=None, timeout=10.0):
        self.calls.append(("GET", url))
        for needle, payload in self.get_routes.items():
            if needle in url:
                return json.dumps(payload).encode()
        raise AssertionError(f"unexpected GET {url}")

    def post_json(self, url, payload, *, headers=None, timeout=None):
        self.calls.append(("POST", url))
        return json.dumps(self.post_payload).encode()


def _ths_user_code_responses(author_id: str = "616834798") -> dict[str, dict]:
    return {
        "post/info/get": {
            "status_code": 0,
            "data": {
                "post": {
                    "user": {
                        "uid": int(author_id),
                        "nickname": "南柯一梦Z",
                        "mobile_user_home_page": (
                            "https://t.10jqka.com.cn/lgt/community/"
                            "personal-homepage.html?user_code=yn3t6k0lk0qnib002f034"
                        ),
                    }
                }
            },
        },
        "user/v1/get_info": {
            "status_code": 0,
            "data": {"nickname": "南柯一梦Z", "fans_count": 321, "post_count": 9},
        },
    }


def test_ths_author_meta_reads_numeric_uid_directly() -> None:
    """数字 ID 直接查资料接口，一个请求即可，且主页指向社区个人页。"""
    fake = _FakeThsApi(_ths_user_code_responses())
    provider = ThsProvider(http=fake, browser=fake)
    meta = provider.author_meta("616834798")
    assert meta is not None
    assert meta.author_id == "616834798"
    assert meta.name == "南柯一梦Z"
    assert meta.fans == 321
    assert meta.posts == 9
    assert meta.profile_url == (
        "https://t.10jqka.com.cn/lgt/community/personal-homepage.html?userid=616834798"
    )
    assert [kind for kind, _ in fake.calls] == ["GET"]
    assert "user/v1/get_info" in fake.calls[0][1]
    assert "uid=616834798" in fake.calls[0][1]


def test_ths_author_meta_keeps_user_code_page_when_known() -> None:
    fake = _FakeThsApi(_ths_user_code_responses())
    provider = ThsProvider(http=fake, browser=fake)
    meta = provider.author_meta(
        "616834798",
        profile_url=("https://c.10jqka.com.cn/lgt/user_page/?user_code=yn3t6k0lk0qnib002f034#/"),
    )
    assert meta is not None
    assert "user_code=yn3t6k0lk0qnib002f034" in meta.profile_url


def test_ths_timeline_resolves_user_code_from_post_when_profile_missing() -> None:
    fake = _FakeThsApi(_ths_user_code_responses(), post_payload=_ths_payload())
    provider = ThsProvider(http=fake, browser=fake)
    outcome = provider.timeline(
        "616834798",
        post_url="https://c.10jqka.com.cn/m/post/discussDetail/?contentId=1f9ociuqym0smm834c823c",
    )
    assert outcome.status == "ok"
    post_calls = [url for kind, url in fake.calls if kind == "POST"]
    assert post_calls[0].endswith("/user_center/open/api/content/v2/get_by_uid")


def test_ths_timeline_rejects_numeric_id_without_post() -> None:
    fake = _FakeThsApi(_ths_user_code_responses())
    provider = ThsProvider(http=fake, browser=fake)
    with pytest.raises(ParseError):
        provider.timeline("616834798")


def _ths_payload() -> dict:
    return {
        "status_code": 0,
        "data": {
            "contents": [
                {
                    "info": {
                        "id": 2429258005,
                        "ctime": 1795777927000,
                        "pc_jump_url": "https://t.10jqka.com.cn/post/p1",
                    },
                    "abstract": {"content": "机器人方向继续看好<br />$华东重机(002685)$ 已上车"},
                    "stat": {"like_num": 8, "comment_num": 3},
                    "image": {"urls": ["//img.example.com/a.png"]},
                    "tag": {"tags": [{"type": "stock", "code": "002685"}]},
                }
            ]
        },
    }


def test_ths_timeline_uses_user_code_from_profile_url() -> None:
    fake = _FakeThsHttp(_ths_payload())
    provider = ThsProvider(http=fake, browser=fake)
    outcome = provider.timeline(
        "819295397",
        author_name="重生之散户一哥",
        profile_url="https://c.10jqka.com.cn/lgt/user_page/?user_code=1179giyc4jr06d6785e69e#/",
    )
    assert outcome.status == "ok"
    assert fake.calls[0][0].endswith("/user_center/open/api/content/v2/get_by_uid")
    assert fake.calls[0][1] == {"user_code": "1179giyc4jr06d6785e69e"}
    post = outcome.items[0]
    assert post.post_id == "2429258005"
    assert post.author_id == "819295397"
    assert post.author_name == "重生之散户一哥"
    assert post.author_profile_url.endswith("user_code=1179giyc4jr06d6785e69e#/")
    assert post.symbol == "002685.SZ"
    assert post.images == ("https://img.example.com/a.png",)
    assert post.reply_count == 3
    assert post.useful_count == 8
    assert outcome.authors[0].author_id == "819295397"


def test_ths_timeline_window_filters_future_posts() -> None:
    payload = _ths_payload()
    payload["data"]["contents"].append(
        {
            "info": {"id": 1, "ctime": 4102444800000, "pc_jump_url": "https://x/1"},
            "abstract": {"content": "未来帖"},
            "stat": {},
            "image": {},
            "tag": {"tags": []},
        }
    )
    fake = _FakeThsHttp(payload)
    provider = ThsProvider(http=fake, browser=fake)
    outcome = provider.timeline(
        "819295397",
        until=datetime(2026, 11, 29, tzinfo=SHANGHAI),
        profile_url="https://c.10jqka.com.cn/lgt/user_page/?user_code=1179giyc4jr06d6785e69e#/",
    )
    assert [post.post_id for post in outcome.items] == ["2429258005"]


def test_taoguba_timeline_parses_mobile_json() -> None:
    fake = _FakeGetTransport(
        {
            "status": True,
            "dto": {
                "pageNo": 1,
                "pageNum": 1,
                "listTopic": [
                    {
                        "newTopicID": "2x4mOI8T6Pm",
                        "topicID": "100",
                        "subject": "11.27日操作梳理",
                        "content": "今天主要做了机器人",
                        "postDate": "2026-11-27 19:25:50",
                        "userName": "我叫江哥",
                        "totalViewNum": "1234",
                        "totalReplyNum": "12",
                        "usefulNum": "5",
                    }
                ],
            },
        }
    )
    provider = TaogubaProvider(transport=fake)
    outcome = provider.timeline("14555170")
    assert outcome.status == "ok"
    post = outcome.items[0]
    assert post.post_id == "2x4mOI8T6Pm"
    assert post.author_id == "14555170"
    assert post.author_name == "我叫江哥"
    assert post.url == "https://www.tgb.cn/a/2x4mOI8T6Pm"
    assert post.title == "11.27日操作梳理"
    assert post.view_count == 1234
    assert post.published_at.tzinfo is not None


def test_taoguba_timeline_rejects_bad_status() -> None:
    provider = TaogubaProvider(transport=_FakeGetTransport({"status": False}))
    with pytest.raises(ParseError):
        provider.timeline("14555170")
