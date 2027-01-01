"""Opt-in daily fallbacks. No clients or network requests at import time."""

import os
from datetime import date
from importlib import import_module

import pandas as pd

from quant.data.ingestion.tencent_adapter import normalize_tencent_daily


def normalize(raw: pd.DataFrame, symbol: str, start: date, end: date, source: str) -> pd.DataFrame:
    if raw.empty:
        return normalize_tencent_daily([], symbol=symbol, start=start, end=end)
    frame = raw.rename(columns={"trade_date": "date", "datetime": "date", "vol": "volume"}).copy()
    if "ts_code" in frame and not (frame["ts_code"].to_numpy() == symbol).all():
        raise ValueError("返回了其他标的")
    frame["date"] = pd.to_datetime(frame["date"].astype(str)).dt.date
    frame = frame.sort_values("date").drop_duplicates("date", keep="last")
    columns = ["date", "open", "close", "high", "low", "volume", "amount"]
    rows = []
    for day, opening, close, high, low, volume, amount in frame[columns].itertuples(
        index=False, name=None
    ):
        lots = float(volume)
        yuan = float(amount) * (1000 if source == "tushare" else 1)
        if not (
            0 < low <= min(opening, close) <= max(opening, close) <= high
            and lots >= 0
            and yuan >= 0
        ):
            raise ValueError("日线字段无效")
        rows.append([day, opening, close, high, low, lots * 100, None, None, yuan / 10000])
    return normalize_tencent_daily(rows, symbol=symbol, start=start, end=end)


class ExtraDaily:
    def __init__(self, source: str, credential: str):
        self.source = source
        self.credential = credential
        self.disabled = False

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        if self.disabled:
            raise RuntimeError("数据源已熔断")
        try:
            if self.source == "tushare":
                client = import_module("tushare").pro_api(self.credential)
                frame = client.daily(
                    ts_code=symbol,
                    start_date=start.strftime("%Y%m%d"),
                    end_date=end.strftime("%Y%m%d"),
                )
            else:
                code, market = symbol.split(".")
                if market not in {"SH", "SZ"}:
                    raise ValueError("不支持该市场")
                client = import_module("pytdx.hq").TdxHq_API(raise_exception=True, auto_retry=False)
                if not client.connect(self.credential, 7709, time_out=5):
                    raise RuntimeError("行情服务器不可用")
                try:
                    records = []
                    for offset in range(0, 8000, 800):
                        page = client.get_security_bars(9, int(market == "SH"), code, offset, 800)
                        if page is None:
                            raise RuntimeError("日线读取失败")
                        records.extend(page)
                        if len(page) < 800 or date.fromisoformat(page[0]["datetime"][:10]) <= start:
                            break
                    frame = pd.DataFrame(records)
                finally:
                    client.disconnect()
            return normalize(frame, symbol, start, end, self.source)
        except Exception as exc:
            if isinstance(exc, ImportError) or any(
                key in str(exc).lower()
                for key in (
                    "限流",
                    "频率",
                    "每分钟",
                    "每小时",
                    "每天",
                    "权限",
                    "429",
                    "too many",
                    "token",
                )
            ):
                self.disabled = True
            raise RuntimeError(f"{self.source} 请求失败：{type(exc).__name__}") from None


def configured() -> dict[str, ExtraDaily]:
    result = {}
    if host := os.getenv("QUANT_PYTDX_HOST"):
        result["pytdx"] = ExtraDaily("pytdx", host)
    if token := os.getenv("QUANT_TUSHARE_TOKEN"):
        result["tushare"] = ExtraDaily("tushare", token)
    return result
