"""传输层（票 67）：Transport 契约、限速、失败分类。

「怎么发请求」与「怎么解析」解耦：同一份 Provider 在本地有头浏览器调试、在服务器无头运行，
解析逻辑一行不用改。测试用注入的 Transport 读录制响应体，不触网。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Protocol

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TransportError(Exception):
    """传输失败。`kind` 决定 runner 是否熔断，不能把所有异常都当 network 重试。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "network",
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


class ParseError(ValueError):
    """页面结构变化：站点改版不是网络抖动，重试只会加重负担。"""


class Transport(Protocol):
    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> bytes: ...


class BrowserTransportProtocol(Protocol):
    """浏览器后端契约（票 67 定义、票 70 实现）。"""

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> bytes: ...

    def session_cookies(self) -> dict[str, str]: ...


def classify_http_status(status: int) -> str:
    """429/403/验证码 → blocked（触发熔断）；5xx → network（可重试）。"""
    if status in (401, 403, 429) or status == 418:
        return "blocked"
    if 500 <= status < 600:
        return "network"
    return "network"


class RateLimiter:
    """按域名令牌桶：单站串行，间隔带随机抖动，避免多任务并发叠加绕过限速。"""

    def __init__(
        self,
        qps: float,
        *,
        sleep_fn=time.sleep,
        clock=time.monotonic,
        jitter: float = 0.4,
    ) -> None:
        self.interval = 1.0 / max(0.01, float(qps))
        self._sleep = sleep_fn
        self._clock = clock
        self.jitter = jitter
        self._next_at = 0.0

    def wait(self) -> float:
        now = self._clock()
        target = max(now, self._next_at)
        delay = target - now
        # 确定性抖动：同一分钟内稳定，避免测试里随机不可复现
        wobble = self.interval * self.jitter * ((int(now * 7) % 5) / 4.0)
        self._next_at = target + self.interval + wobble
        if delay > 0:
            self._sleep(delay)
        return delay


class HttpTransport:
    """curl_cffi 通道（项目已装 0.17，零新增依赖），伪装常见浏览器 TLS 指纹。"""

    def __init__(
        self,
        *,
        qps: float = 0.5,
        timeout: float = 10.0,
        base_headers: Mapping[str, str] | None = None,
        limiter: RateLimiter | None = None,
    ) -> None:
        self.timeout = timeout
        self.headers = {"User-Agent": DEFAULT_USER_AGENT, **dict(base_headers or {})}
        self.cookies: dict[str, str] = {}
        self.limiter = limiter or RateLimiter(qps)

    def set_cookies(self, cookies: Mapping[str, str]) -> None:
        """票 70：把浏览器真实访问产生的 cookie 注入 HTTP 会话（不逆向 hexin-v）。"""
        self.cookies.update(dict(cookies))

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        from curl_cffi import requests as curl_requests

        self.limiter.wait()
        merged = {**self.headers, **dict(headers or {})}
        try:
            response = curl_requests.get(
                url,
                headers=merged,
                cookies=dict(self.cookies) or None,
                timeout=timeout or self.timeout,
                impersonate="chrome",
            )
        except Exception as exc:  # noqa: BLE001 - 底层异常统一成 TransportError
            raise TransportError(f"{type(exc).__name__}: {exc}", kind="network") from exc
        status = int(response.status_code)
        if status != 200:
            kind = classify_http_status(status)
            raise TransportError(f"HTTP {status}", kind=kind, status=status)
        return bytes(response.content)

    def post_json(
        self,
        url: str,
        payload: Mapping[str, object],
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        """同花顺主页接口要求 POST JSON；与 GET 共用同一限速与 cookie 会话。"""
        from curl_cffi import requests as curl_requests

        self.limiter.wait()
        merged = {"Content-Type": "application/json", **self.headers, **dict(headers or {})}
        try:
            response = curl_requests.post(
                url,
                json=dict(payload),
                headers=merged,
                cookies=dict(self.cookies) or None,
                timeout=timeout or self.timeout,
                impersonate="chrome",
            )
        except Exception as exc:  # noqa: BLE001 - 底层异常统一成 TransportError
            raise TransportError(f"{type(exc).__name__}: {exc}", kind="network") from exc
        status = int(response.status_code)
        if status != 200:
            kind = classify_http_status(status)
            raise TransportError(f"HTTP {status}", kind=kind, status=status)
        return bytes(response.content)


class BrowserTransport:
    """Playwright 浏览器后端（票 70）：本地有头可调试、服务器无头可跑。

    **不逆向 `hexin-v`**：以普通访客身份正常访问一次首页，把真实产生的 cookie 注入
    `HttpTransport`；过期后重新预热。逆向算法一旦改版就全废，且属于规避技术措施。
    Playwright 是可选依赖，未安装时抛 `browser_unavailable`，不影响其它平台。
    """

    def __init__(
        self,
        *,
        headless: bool = True,
        qps: float = 0.2,
        timeout: float = 20.0,
        wait_selector: str | None = None,
        limiter: RateLimiter | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        channel: str | None = "chrome",
    ) -> None:
        self.headless = headless
        self.timeout = timeout
        self.wait_selector = wait_selector
        self.user_agent = user_agent
        self.channel = channel
        self.limiter = limiter or RateLimiter(qps)
        self._cookies: dict[str, str] = {}

    def _launch(self, playwright):
        """优先复用系统已装的 Chrome（无需下载 chromium 二进制）；失败再回内置浏览器。"""
        if self.channel:
            try:
                return playwright.chromium.launch(headless=self.headless, channel=self.channel)
            except Exception:  # noqa: BLE001 - 系统 Chrome 不可用时走内置
                pass
        return playwright.chromium.launch(headless=self.headless)

    def _playwright(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise TransportError(
                "Playwright 未安装：pip install playwright && playwright install chromium",
                kind="browser_unavailable",
            ) from exc
        return sync_playwright().start()

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> bytes:
        self.limiter.wait()
        budget = int((timeout or self.timeout) * 1000)
        playwright = self._playwright()
        try:
            browser = self._launch(playwright)
            try:
                context = browser.new_context(user_agent=self.user_agent)
                page = context.new_page()
                extra = dict(headers or {})
                if extra:
                    page.set_extra_http_headers(extra)
                page.goto(url, wait_until="domcontentloaded", timeout=budget)
                if self.wait_selector:
                    page.wait_for_selector(self.wait_selector, timeout=budget)
                content = page.content()
                self._cookies = {
                    str(cookie.get("name", "")): str(cookie.get("value", ""))
                    for cookie in context.cookies()
                    if cookie.get("name")
                }
                return content.encode("utf-8")
            finally:
                browser.close()
        except TransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - 浏览器异常统一成 TransportError
            raise TransportError(
                f"{type(exc).__name__}: {exc}", kind="browser_unavailable"
            ) from exc
        finally:
            playwright.stop()

    def session_cookies(self) -> dict[str, str]:
        return dict(self._cookies)

    def prewarm(self, url: str = "http://t.10jqka.com.cn/") -> dict[str, str]:
        """正常访问首页拿 cookie；403/302 登录页时由 Provider 调用。"""
        self.get(url)
        return self.session_cookies()


def error_kind_of(exc: BaseException) -> str:
    """把任意异常归到熔断语义：解析错误不重试，风控错误熔断。"""
    if isinstance(exc, TransportError):
        return exc.kind
    if isinstance(exc, ParseError):
        return "parse"
    return "network"


__all__ = [
    "BrowserTransport",
    "BrowserTransportProtocol",
    "HttpTransport",
    "ParseError",
    "RateLimiter",
    "Transport",
    "TransportError",
    "classify_http_status",
    "error_kind_of",
]
