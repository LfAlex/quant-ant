"""Ingestion 适配器协议与共享网络设施（限流、指数退避重试、单标的硬超时）。

契约见详细设计 §2.2/§5.1：主源优先、失败切换补源、关键字段别名校验。
"""

from __future__ import annotations

import random
import signal
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from typing import Any, Protocol, cast, runtime_checkable

import pandas as pd
from pydantic import BaseModel

from quant.core.numeric import numeric_series


class FinancialReport(BaseModel):
    """财务报告（PIT 三要素：report_period + announce_date + 指标）。"""

    symbol: str
    report_period: str  # 2024Q1/Q2/Q3/Q4
    announce_date: date
    revenue: float | None = None
    net_profit: float | None = None
    total_assets: float | None = None
    total_liab: float | None = None
    roe: float | None = None
    yoy_profit: float | None = None
    is_audited: bool | None = None
    source: str | None = None
    debt_ratio: float | None = None


class BalanceSheet(BaseModel):
    """资产负债表两项（元）：资产总计 / 负债合计，带源侧真实公告日（可缺）。"""

    symbol: str
    report_period: str
    total_assets: float
    total_liab: float
    announce_date: date | None = None
    source: str | None = None


@runtime_checkable
class IngestionAdapter(Protocol):
    """数据源适配器协议：所有外部数据只能经实现本协议的适配器入库。"""

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """原始价 OHLCV（不复权）。"""
        ...

    def fetch_events(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """除权除息事件。"""
        ...

    def fetch_financials(self, symbol: str, start_year: int | None = None) -> list[FinancialReport]:
        """财务报告（含公告日，PIT 用）。"""
        ...

    def fetch_calendar(self) -> pd.DataFrame:
        """交易日历。"""
        ...


class SourceBanned(RuntimeError):
    """数据源主动封禁（如 baostock 10001011「黑名单用户」）。

    与瞬时网络故障不同：重试只会加重限流，调用方必须立刻放弃这个源并显式失败，
    不能把「被封禁」当成「当日无数据」静默跳过。
    """


class StalledFetch(TimeoutError):
    """单标的抓取超过预算：远端连接卡住，不能让一夜预算只烧在一只票上。"""


def call_with_backoff[T](
    fn: Callable[..., T],
    *args: Any,
    attempts: int = 4,
    base_delay: float = 1.0,
    max_delay: float = 30.0,
    retry_if: Callable[[Exception], bool] | None = None,
    **kwargs: Any,
) -> T:
    """指数退避重试：1s → 2s → 4s（含 ±30% 抖动）。

    retry_if 返回 False 表示确定性错误（如接口对该标的恒定返回 null），立即抛出。
    """
    delay = base_delay
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return fn(*args, **kwargs)
        except (SourceBanned, StalledFetch):
            # 封禁不是瞬时故障：重试只会加重限流；卡死也不是——定时器是一次性的，
            # 吞掉它的那次重试会在没有保护的情况下挂在同一条 socket 上。
            raise
        except Exception as exc:  # 网络源的异常类型不可枚举，统一兜底
            last = exc
            if attempt == attempts - 1 or (retry_if is not None and not retry_if(exc)):
                break
            time.sleep(min(delay, max_delay) * (1 + random.random() * 0.3))
            delay *= 2
    raise RuntimeError(
        f"{getattr(fn, '__name__', fn)} 重试 {attempts} 次仍失败"
        if last is None or attempt == attempts - 1
        else f"{getattr(fn, '__name__', fn)} 确定性失败，不再重试"
    ) from last


class RateLimiter:
    """单连接限流：相邻请求至少间隔 min_interval 秒。"""

    def __init__(self, min_interval: float = 0.5) -> None:
        self.min_interval = min_interval
        self._last = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        delta = now - self._last
        if delta < self.min_interval:
            time.sleep(self.min_interval - delta)
        self._last = time.monotonic()


HTTP_TIMEOUT_SECONDS = 30.0
DNS_TIMEOUT_SECONDS = 15.0

_REQUEST_TIMEOUT_MARK = "_quant_default_timeout"
_GAI_TIMEOUT_MARK = "_quant_default_timeout"


def install_network_timeouts(
    *,
    http_timeout: float = HTTP_TIMEOUT_SECONDS,
    dns_timeout: float = DNS_TIMEOUT_SECONDS,
) -> None:
    """给第三方抓取库补默认网络超时（幂等，重复安装只生效第一次）。

    akshare 底层的 requests 调用大多不传 timeout，连接/读取会无限期阻塞；
    requests 的 timeout 也覆盖不到 getaddrinfo——macOS 上 mDNS 解析不返回时
    线程会停在 `__select_nocancel` 上数小时（2026-11-30 日终任务卡死即此）。
    因此 DNS 解析单独放到守护线程里限时等待；超时的守护线程随解析结束自行退出。
    """
    _install_requests_timeout(http_timeout)
    _install_getaddrinfo_timeout(dns_timeout)


def _install_requests_timeout(seconds: float) -> None:
    import requests

    session_cls = requests.Session
    if getattr(session_cls.request, _REQUEST_TIMEOUT_MARK, False):
        return
    original = session_cls.request

    def request(self, method, url, *args, **kwargs):
        if len(args) < 7 and kwargs.get("timeout") is None:
            kwargs["timeout"] = seconds
        return original(self, method, url, *args, **kwargs)

    setattr(request, _REQUEST_TIMEOUT_MARK, True)
    session_cls.request = request


def _install_getaddrinfo_timeout(seconds: float) -> None:
    import socket

    if getattr(socket.getaddrinfo, _GAI_TIMEOUT_MARK, False):
        return
    original = socket.getaddrinfo

    def getaddrinfo(*args, **kwargs):
        outcome: list[Any] = []
        failure: list[BaseException] = []
        finished = threading.Event()

        def resolve() -> None:
            try:
                outcome.append(original(*args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - 原样回抛给调用方
                failure.append(exc)
            finally:
                finished.set()

        threading.Thread(target=resolve, name="dns-resolve", daemon=True).start()
        if not finished.wait(seconds):
            host = args[0] if args else kwargs.get("host", "")
            raise TimeoutError(f"DNS 解析超过 {seconds:.0f}s 未返回：{host}")
        if failure:
            raise failure[0]
        return outcome[0]

    setattr(getaddrinfo, _GAI_TIMEOUT_MARK, True)
    socket.getaddrinfo = getaddrinfo


@contextmanager
def fetch_budget(seconds: int) -> Iterator[None]:
    """POSIX 主线程内的硬超时；其余场景退化为无超时（不误伤非生产调用方）。

    akshare 的 requests 调用不带 socket 超时，一次对端半关的连接能让进程停在
    read() 上几十分钟；baostock 更狠——`query_dividend_data` 返回 error_code=0
    之后 `rs.next()` 能无限期挂在 socket 上，连异常都不抛。SIGALRM 是唯一能从
    这种阻塞里打断的手段。
    """
    if seconds <= 0:
        yield
        return
    on_main = threading.current_thread() is threading.main_thread()
    if not on_main or not hasattr(signal, "SIGALRM"):
        yield
        return

    def _fire(signum: int, frame: object) -> None:
        raise StalledFetch(f"单标的抓取超过 {seconds}s 预算，判定连接卡死并跳过")

    previous = signal.signal(signal.SIGALRM, _fire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def check_turnover_fraction(
    values: pd.Series,
    *,
    source: str,
    symbol: str,
) -> pd.Series:
    """守住日线 `turnover_rate` 的唯一入库口径：**小数**（0.0096 = 0.96%）。

    两个源的原始单位不同（新浪 `turnover` 小数 / baostock `turn` 百分比），
    原样写同一列会让 `circ_mv = amount / turnover_rate` 静默差 100 倍（票 56）。
    A 股单日换手率不可能超过 100%，也不可能为负：越界就是口径破了，
    报错让它炸在入库，而不是写进库再让市值过滤悄悄淘汰标的。
    """
    numeric = numeric_series(values)
    bad = cast(pd.Series, numeric[(numeric < 0) | (numeric > 1)])
    if not bad.empty:
        sample = "、".join(f"{value:.4f}" for value in bad.head(3))
        raise ValueError(
            f"{source} {symbol} 换手率不在小数口径 [0, 1] 内：{bad.size} 行越界（{sample}）"
        )
    return numeric
