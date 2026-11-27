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
