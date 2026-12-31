"""baostock 补源适配器。

日 K（adjustflag=3 不复权）+ tradestatus/isST 状态。
输出与 AkShare 同构，额外包含 tradestatus/isST 字段。

口径：volume 原始单位「股」÷100 转「手」；turn 原始单位「百分比」÷100 转「小数」换手率，
两者都与 AkShare 对齐（票 56）。
"""

from __future__ import annotations

import contextlib
import re
import time
from datetime import date

import baostock as bs
import pandas as pd

from quant.core.config import get_settings
from quant.data.ingestion.base import (
    FinancialReport,
    RateLimiter,
    SourceBanned,
    call_with_backoff,
    check_turnover_fraction,
)
from quant.data.ingestion.events_parse import parse_baostock_events
from quant.data.ingestion.financial_parse import parse_baostock_financials
from quant.data.minute_store import MINUTE_COLUMNS, empty_minute_frame

_BAOSTOCK_FIELDS = "date,code,open,high,low,close,volume,amount,turn,pctChg,tradestatus,isST"
_BAOSTOCK_MINUTE_FIELDS = "date,time,code,open,high,low,close,volume,amount"

# 访问过快被封禁：与瞬时故障不同，重试只会延长封禁，必须让调用方立刻看见。
_BLACKLIST_CODE = "10001011"
# 服务端会话过期：登录态还缓存在本地，不重置就会让后续每个请求都撞上同一个错误码。
_SESSION_EXPIRED_CODE = "10001001"
# 网络/连接类错误：旧 socket 可能已半关，必须作废登录态、重新 connect 后再试。
_NETWORK_ERROR_CODES = frozenset(
    {
        "10002001",  # socket 错误
        "10002002",  # 连接失败
        "10002003",  # 连接超时
        "10002004",  # 连接被关闭
        "10002005",  # 发送失败
        "10002006",  # 发送超时
        "10002007",  # 接收失败（网络接收错误）
        "10002008",  # 接收超时
    }
)
_LOGIN_ATTEMPTS = 3
_LOGIN_RETRY_BASE_DELAY = 1.0


def _source_error(label: str, code: str, msg: str) -> RuntimeError:
    text = f"baostock {label} 失败: {code} {msg}"
    return SourceBanned(text) if code == _BLACKLIST_CODE else RuntimeError(text)


def _to_baostock_symbol(symbol: str) -> str:
    """统一 symbol → baostock 格式（sh.600519 / sz.000001）。"""
    code, exchange = symbol.split(".")
    return f"{exchange.lower()}.{code}"


def _from_baostock_symbol(bs_code: str) -> str:
    """baostock code → 统一 symbol（sh.600519 → 600519.SH）。"""
    exchange, code = bs_code.split(".")
    return f"{code}.{exchange.upper()}"


def _normalize_daily(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """标准化 baostock 日线数据，输出与 AkShare 同构。"""
    if df.empty:
        return pd.DataFrame(
            columns=pd.Index(
                [
                    "date",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "amount",
                    "turnover_rate",
                    "amplitude",
                    "pct_change",
                    "change",
                    "tradestatus",
                    "isST",
                ]
            )
        )

    out = df.copy()
    out["date"] = pd.to_datetime(out["date"]).dt.date  # type: ignore[union-attr]

    numeric_cols = ["open", "high", "low", "close", "volume", "amount", "turn", "pctChg"]
    for col in numeric_cols:
        out[col] = pd.to_numeric(out[col], errors="coerce")

    out["volume"] = (out["volume"] / 100).round(0).astype("Int64")  # 股→手
    # baostock `turn` 是百分比（3.54 = 3.54%），入库口径是小数：与 AkShare 同列必须换算（票 56）
    out["turnover_rate"] = check_turnover_fraction(
        out["turn"] / 100, source="baostock", symbol=symbol
    )
    out["pct_change"] = out["pctChg"]

    prev_close = out["close"].shift(1)  # type: ignore[union-attr]
    out["amplitude"] = ((out["high"] - out["low"]) / prev_close * 100).round(2)
    out["change"] = (out["close"] - prev_close).round(2)

    out["tradestatus"] = pd.to_numeric(out["tradestatus"], errors="coerce").astype("Int64")  # type: ignore[union-attr]
    out["isST"] = pd.to_numeric(out["isST"], errors="coerce").astype("Int64")  # type: ignore[union-attr]

    out.loc[out.index[0], ["amplitude", "pct_change", "change"]] = 0.0

    return out.sort_values(by="date").reset_index(drop=True)[  # type: ignore[arg-type]
        [
            "date",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "amount",
            "turnover_rate",
            "amplitude",
            "pct_change",
            "change",
            "tradestatus",
            "isST",
        ]
    ]


def _normalize_minutes(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """标准化 baostock 分钟线；volume 保持源侧原始单位「股」。"""
    if df.empty:
        return empty_minute_frame()
    out = df.copy()
    # time 格式为 YYYYMMDDHHMMSSmmm；分钟 K 线只需秒级精度。
    out["datetime"] = pd.to_datetime(
        out["time"].astype(str).str[:14], format="%Y%m%d%H%M%S", errors="coerce"
    )
    out["symbol"] = symbol
    for column in ("open", "high", "low", "close", "volume", "amount"):
        out[column] = pd.to_numeric(out[column], errors="coerce").astype(  # type: ignore[union-attr]
            "float64"
        )
    out = out.loc[:, MINUTE_COLUMNS]
    out = out[out["datetime"].notna() & out["close"].notna()]
    return (
        out.sort_values("datetime")
        .drop_duplicates(subset="datetime", keep="last")
        .reset_index(drop=True)
    )


class BaostockAdapter:
    """baostock 补源：单连接限流 + 指数退避重试。

    注意：baostock 需要先 login 再查询，每次查询前确保已 login。
    """

    def __init__(
        self,
        min_interval: float = 0.3,
        *,
        user_id: str | None = None,
        password: str | None = None,
    ) -> None:
        self._limiter = RateLimiter(min_interval)
        self._logged_in = False
        self._banned: str | None = None
        self._user_id = user_id
        self._password = password
        self._last_error_code: str | None = None

    @property
    def banned(self) -> str | None:
        """封禁原因；非空表示本进程不应再为该源花费任何请求延迟。"""
        return self._banned

    def _error(self, label: str, code: str, msg: str) -> RuntimeError:
        # 封禁是账号级且持续的：一次命中后，逐票重试只是把整夜预算花在注定失败的登录上。
        if code == _BLACKLIST_CODE:
            self._banned = f"{label}: {code} {msg}"
        return _source_error(label, code, msg)

    def _login_once(self) -> None:
        user_id, password = self._user_id, self._password
        if user_id is None:
            settings = get_settings()
            user_id, password = settings.baostock_user_id, settings.baostock_password
        # 凭证只从配置读（.env 已 gitignore）；未配置保持匿名共享身份
        result = bs.login(user_id=user_id, password=password or "") if user_id else bs.login()
        if result.error_code != "0":
            self._last_error_code = str(result.error_code)
            raise self._error("login", result.error_code, result.error_msg)
        self._last_error_code = None
        self._logged_in = True

    def _ensure_login(self) -> None:
        if self._banned is not None:
            raise SourceBanned(f"baostock login 跳过（本进程已判定封禁：{self._banned}）")
        if self._logged_in:
            return
        last_error: Exception | None = None
        for attempt in range(_LOGIN_ATTEMPTS):
            try:
                self._login_once()
                return
            except SourceBanned:
                raise
            except RuntimeError as exc:
                last_error = exc
                # 账号/参数类错误重试无意义；网络类错误先作废旧 socket 再重连
                code = self._last_error_code
                if code not in _NETWORK_ERROR_CODES or attempt == _LOGIN_ATTEMPTS - 1:
                    raise
                self._logged_in = False
                # 不调用 bs.logout：半关 socket 上的 logout 自身可能阻塞；
                # 下一次 bs.login() 会直接新建并替换 default_socket。
                time.sleep(_LOGIN_RETRY_BASE_DELAY * (2**attempt))
        if last_error is not None:
            raise last_error

    def logout(self) -> None:
        """登出并把登录态清干净：socket 半关时 `bs.logout()` 自己也能挂住或抛。

        先置 `_logged_in = False` 再登出——卡死被 SIGALRM 打断后，调用方靠这个方法
        作废会话；若登录态还留着，下一只票会在一条死 socket 上继续查。
        """
        if not self._logged_in:
            return
        self._logged_in = False
        with contextlib.suppress(Exception):
            bs.logout()

    def _call(self, fn, **kwargs):
        self._ensure_login()
        self._limiter.wait()
        return call_with_backoff(fn, **kwargs)

    def _query_result(self, fn, **kwargs):
        """查询结果；会话过期或网络错误时重建连接重试一次。"""
        rs = self._call(fn, **kwargs)
        if rs.error_code not in (_SESSION_EXPIRED_CODE, *_NETWORK_ERROR_CODES):
            return rs
        network_error = rs.error_code in _NETWORK_ERROR_CODES
        self._logged_in = False
        if network_error:
            # 坏 socket 上的 logout 可能一直等不到响应；下次 login 会直接替换它。
            time.sleep(_LOGIN_RETRY_BASE_DELAY)
        else:
            with contextlib.suppress(Exception):
                bs.logout()
        rs = self._call(fn, **kwargs)
        return rs

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        return self._fetch_daily_k(symbol, start, end, adjustflag="3")

    def fetch_minutes(
        self, symbol: str, start: date, end: date, *, frequency: str = "5"
    ) -> pd.DataFrame:
        """按日期拉取不复权历史分钟线，当前仅开放 baostock 支持的 5 分钟周期。"""
        if frequency != "5":
            raise ValueError(f"baostock 历史分钟线仅支持 frequency='5'，收到 {frequency!r}")
        rs = self._query_result(
            bs.query_history_k_data_plus,
            code=_to_baostock_symbol(symbol),
            fields=_BAOSTOCK_MINUTE_FIELDS,
            start_date=start.strftime("%Y-%m-%d"),
            end_date=end.strftime("%Y-%m-%d"),
            frequency=frequency,
            adjustflag="3",
        )
        if rs.error_code != "0":
            raise self._error("5分钟线查询", rs.error_code, rs.error_msg)
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        return _normalize_minutes(pd.DataFrame(rows, columns=pd.Index(rs.fields)), symbol)

    def fetch_daily_adjusted(
        self,
        symbol: str,
        start: date,
        end: date,
        *,
        adjust: str = "qfq",
    ) -> pd.DataFrame:
        """复权日线，仅用于对照校验，禁止写入原始价库。

        adjust: qfq=前复权（baostock adjustflag=2）/ hfq=后复权（1）。
        """
        flags = {"qfq": "2", "hfq": "1"}
        if adjust not in flags:
            raise ValueError(f"不支持的复权口径 {adjust!r}，可选 {sorted(flags)}")
        return self._fetch_daily_k(symbol, start, end, adjustflag=flags[adjust])

    def _fetch_daily_k(
        self,
        symbol: str,
        start: date,
        end: date,
        *,
        adjustflag: str,
    ) -> pd.DataFrame:
        bs_symbol = _to_baostock_symbol(symbol)
        rs = self._query_result(
            bs.query_history_k_data_plus,
            code=bs_symbol,
            fields=_BAOSTOCK_FIELDS,
            start_date=start.strftime("%Y-%m-%d"),
            end_date=end.strftime("%Y-%m-%d"),
            frequency="d",
            adjustflag=adjustflag,
        )
        if rs.error_code != "0":
            raise self._error("query", rs.error_code, rs.error_msg)
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        df = pd.DataFrame(rows, columns=pd.Index(rs.fields))
        return _normalize_daily(df, symbol)

    def fetch_events(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        bs_symbol = _to_baostock_symbol(symbol)
        rows: list[dict[str, str]] = []
        for year in range(start.year, end.year + 1):
            rows.extend(
                self._query_rows(
                    bs.query_dividend_data,
                    code=bs_symbol,
                    year=str(year),
                    yearType="report",
                )
            )
        return parse_baostock_events(rows, symbol, start, end)

    def fetch_financials(self, symbol: str, start_year: int | None = None) -> list[FinancialReport]:
        """利润/资产负债/成长三表按季度抓取，公告日取 pubDate。"""
        bs_symbol = _to_baostock_symbol(symbol)
        begin = start_year if start_year is not None else date.today().year - 10
        profit_rows: list[dict[str, str]] = []
        balance_rows: list[dict[str, str]] = []
        growth_rows: list[dict[str, str]] = []
        for year in range(max(begin, 2007), date.today().year + 1):
            for quarter in (1, 2, 3, 4):
                profit = self._query_rows(
                    bs.query_profit_data, code=bs_symbol, year=year, quarter=quarter
                )
                if not profit:
                    continue
                profit_rows.extend(profit)
                balance_rows.extend(
                    self._query_rows(
                        bs.query_balance_data, code=bs_symbol, year=year, quarter=quarter
                    )
                )
                growth_rows.extend(
                    self._query_rows(
                        bs.query_growth_data, code=bs_symbol, year=year, quarter=quarter
                    )
                )
        return parse_baostock_financials(profit_rows, balance_rows, growth_rows, symbol)

    def _query_rows(self, fn, **kwargs) -> list[dict[str, str]]:
        rs = self._query_result(fn, **kwargs)
        if rs.error_code != "0":
            raise self._error("query", rs.error_code, rs.error_msg)
        fields = list(rs.fields)
        rows: list[dict[str, str]] = []
        while rs.next():
            rows.append(dict(zip(fields, rs.get_row_data(), strict=True)))
        return rows

    def fetch_calendar(self) -> pd.DataFrame:
        def _query():
            self._ensure_login()
            rs = bs.query_trade_dates(start_date="2006-01-01", end_date="2027-12-31")
            if rs.error_code != "0":
                raise self._error("query_trade_dates", rs.error_code, rs.error_msg)
            rows = []
            while rs.next():
                rows.append(rs.get_row_data())
            return pd.DataFrame(rows, columns=pd.Index(rs.fields))

        return call_with_backoff(_query)

    # ---- 额外能力：指数成分与指数日线 ----

    def fetch_valuation(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """baostock 日频估值 → [trade_date, pe_ttm, pb]。"""
        bs_symbol = _to_baostock_symbol(symbol)
        rs = self._query_result(
            bs.query_history_k_data_plus,
            code=bs_symbol,
            fields="date,peTTM,pbMRQ",
            start_date=start.strftime("%Y-%m-%d"),
            end_date=end.strftime("%Y-%m-%d"),
            frequency="d",
            adjustflag="3",
        )
        if rs.error_code != "0":
            raise self._error("估值查询", rs.error_code, rs.error_msg)
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        if not rows:
            return pd.DataFrame(columns=pd.Index(["trade_date", "pe_ttm", "pb"]))
        df = pd.DataFrame(rows, columns=pd.Index(rs.fields))
        return (
            pd.DataFrame(
                {
                    "trade_date": pd.to_datetime(df["date"]).dt.date,
                    "pe_ttm": pd.to_numeric(df["peTTM"], errors="coerce"),
                    "pb": pd.to_numeric(df["pbMRQ"], errors="coerce"),
                }
            )
            .sort_values("trade_date")
            .reset_index(drop=True)
        )

    def fetch_industry(self, as_of: date) -> pd.DataFrame:
        """证监会行业分类（baostock）→ [symbol, sw_code, sw_name, effective_date]。"""
        rows = self._query_rows(bs.query_stock_industry)
        records = []
        for row in rows:
            raw = (row.get("industry") or "").strip()
            if not raw:
                continue
            match = re.match(r"([A-Za-z]+\d*)", raw)
            code = match.group(1) if match else raw[:8]
            name = raw[len(code) :] if match else raw
            records.append(
                {
                    "symbol": _from_baostock_symbol(row["code"]),
                    "sw_code": code or raw[:8],
                    "sw_name": name[:32],
                    "effective_date": pd.to_datetime(row["updateDate"]).date(),
                }
            )
        if not records:
            return pd.DataFrame(
                columns=pd.Index(["symbol", "sw_code", "sw_name", "effective_date"])
            )
        return pd.DataFrame(records).drop_duplicates(subset=["symbol", "sw_code", "effective_date"])

    def fetch_index_members(self, as_of: date) -> pd.DataFrame:
        """按指定日期查询沪深300成分 → [symbol, name, weight, snap_date]。

        历史月度快照主源：官方仅发布最新一期，baostock 支持任意历史日期。
        """
        rs = self._query_result(bs.query_hs300_stocks, date=as_of.strftime("%Y-%m-%d"))
        if rs.error_code != "0":
            raise self._error("query_hs300_stocks", rs.error_code, rs.error_msg)
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        df = pd.DataFrame(rows, columns=pd.Index(rs.fields))
        return pd.DataFrame(
            {
                "symbol": [_from_baostock_symbol(code) for code in df["code"]],
                "name": df["code_name"],
                "weight": [float("nan")] * len(df),
                "snap_date": as_of,
            }
        )

    def fetch_index_daily(self, index_code: str, start: date, end: date) -> pd.DataFrame:
        """指数日线 → [trade_date, open, high, low, close, volume, amount]。"""
        code, exchange = index_code.split(".")
        rs = self._query_result(
            bs.query_history_k_data_plus,
            code=f"{exchange.lower()}.{code}",
            fields="date,open,high,low,close,volume,amount",
            start_date=start.strftime("%Y-%m-%d"),
            end_date=end.strftime("%Y-%m-%d"),
            frequency="d",
            adjustflag="3",
        )
        if rs.error_code != "0":
            raise self._error("指数日线", rs.error_code, rs.error_msg)
        rows = []
        while rs.next():
            rows.append(rs.get_row_data())
        df = pd.DataFrame(rows, columns=pd.Index(rs.fields))
        out = pd.DataFrame(
            {
                "trade_date": pd.to_datetime(df["date"]).dt.date,
                "open": pd.to_numeric(df["open"], errors="coerce"),
                "high": pd.to_numeric(df["high"], errors="coerce"),
                "low": pd.to_numeric(df["low"], errors="coerce"),
                "close": pd.to_numeric(df["close"], errors="coerce"),
                "volume": pd.to_numeric(df["volume"], errors="coerce"),
                "amount": pd.to_numeric(df["amount"], errors="coerce"),
            }
        )
        return out.sort_values("trade_date").reset_index(drop=True)  # type: ignore[arg-type]
