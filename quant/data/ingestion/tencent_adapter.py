"""腾讯历史日线兜底源。

仅在新浪 CDR 股本解析失败且 baostock 不可用时启用。使用不复权 ``day``
节点，避免 ``qfqday`` 的复权价污染原始价 Parquet。
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import requests

from quant.core.numeric import numeric_series
from quant.data.ingestion.base import RateLimiter, call_with_backoff, check_turnover_fraction

_KLINE_URL = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
_TIMEOUT_SECONDS = 20.0
_COLUMNS = [
    "date",
    "open",
    "close",
    "high",
    "low",
    "volume_shares",
    "unused",
    "turnover_pct",
    "amount_wan",
]


def _to_tencent_symbol(symbol: str) -> str:
    code, exchange = symbol.split(".")
    if exchange not in {"SH", "SZ", "BJ"}:
        raise ValueError(f"腾讯日线不支持交易所 {exchange!r}：{symbol}")
    return f"{exchange.lower()}{code}"


def normalize_tencent_daily(
    rows: list[list[object]],
    symbol: str,
    *,
    start: date | None = None,
    end: date | None = None,
) -> pd.DataFrame:
    """腾讯行顺序：日期/开/收/高/低/量(股)/占位/换手率(%)/额(万元)。"""
    records = [row[:9] for row in rows if len(row) >= 6]
    if not records:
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

    frame = pd.DataFrame(records, columns=pd.Index(_COLUMNS[: len(records[0])]))
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce").dt.date
    for column in ("open", "high", "low", "close", "volume_shares"):
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    frame["volume"] = (frame["volume_shares"] / 100).round(0).astype("Int64")
    if "turnover_pct" in frame:
        turnover_pct = numeric_series(frame["turnover_pct"])
    else:
        turnover_pct = pd.Series(pd.NA, index=frame.index, dtype="Float64")
    frame["turnover_rate"] = check_turnover_fraction(
        turnover_pct / 100, source="tencent", symbol=symbol
    )
    if "amount_wan" in frame:
        frame["amount"] = numeric_series(frame["amount_wan"]) * 10000
    else:
        frame["amount"] = pd.NA

    prev_close = frame["close"].shift(1)
    frame["amplitude"] = ((frame["high"] - frame["low"]) / prev_close * 100).round(2)
    frame["pct_change"] = ((frame["close"] - prev_close) / prev_close * 100).round(4)
    frame["change"] = (frame["close"] - prev_close).round(2)
    if len(frame):
        frame.loc[frame.index[0], ["amplitude", "pct_change", "change"]] = 0.0
    frame["tradestatus"] = pd.array([pd.NA] * len(frame), dtype="Int64")
    frame["isST"] = pd.array([pd.NA] * len(frame), dtype="Int64")
    frame = frame.loc[frame["date"].notna() & frame["close"].notna()]
    # 先利用接口多返回的前置行算前收，再过滤请求窗口；否则窗口首日会被置 0。
    frame = frame.sort_values("date").reset_index(drop=True)
    if start is not None:
        frame = frame.loc[frame["date"] >= start]
    if end is not None:
        frame = frame.loc[frame["date"] <= end]
    return frame.reset_index(drop=True)[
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


class TencentAdapter:
    """腾讯历史日线；单连接限流并复用共享退避策略。"""

    def __init__(self, min_interval: float = 0.5) -> None:
        self._limiter = RateLimiter(min_interval)

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        tencent_symbol = _to_tencent_symbol(symbol)

        def _fetch() -> list[list[object]]:
            self._limiter.wait()
            response = requests.get(
                _KLINE_URL,
                params={
                    "param": (f"{tencent_symbol},day,{start.isoformat()},{end.isoformat()},2000,")
                },
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("code") != 0:
                raise RuntimeError(f"腾讯日线返回错误：{payload.get('msg') or payload.get('code')}")
            node = payload.get("data", {}).get(tencent_symbol, {})
            rows = node.get("day") or node.get("qfqday") or []
            # 接口偶尔只给 qfqday；显式空复权参数正常应为 day。若发生回退，
            # 拒绝静默写入可能复权的价格，交由编排记录失败。
            if "day" not in node and rows:
                raise RuntimeError("腾讯日线缺少不复权 day 节点")
            return rows

        rows = call_with_backoff(_fetch, attempts=3)
        return normalize_tencent_daily(rows, symbol, start=start, end=end)
