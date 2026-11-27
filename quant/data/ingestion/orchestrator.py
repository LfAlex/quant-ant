"""主备编排：AkShare 主源优先，失败自动切换 baostock 补源。

编排策略：
1. 尝试 AkShare 主源
2. 主源失败（异常或空数据）→ 记录切换日志 → 尝试 baostock 补源
3. 补源也失败 → 抛出异常

所有切换事件记录到 logs/source_switches.jsonl。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

import pandas as pd

from quant.core.logger import logger
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter


class DailySource(Protocol):
    """双源编排所需的最小日线数据源接口。"""

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """返回含可解析 ``date`` 列的日线数据；无数据返回空表，失败可抛异常。"""
        ...


class SourceOrchestrator:
    """双源编排器：主源优先，失败自动切换补源。"""

    def __init__(
        self,
        primary: DailySource | None = None,
        fallback: DailySource | None = None,
        log_dir: Path | None = None,
    ) -> None:
        self.primary = primary or AkShareAdapter()
        self.fallback = fallback or BaostockAdapter()
        self.log_dir = log_dir or Path("logs")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._switch_log = self.log_dir / "source_switches.jsonl"

    def fetch_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        *,
        expected_days: set[date] | None = None,
    ) -> tuple[pd.DataFrame, str]:
        """获取日线；精确同步时主源缺少预期交易日则由补源补齐。"""
        try:
            df = self.primary.fetch_daily(symbol, start, end)
            if df.empty:
                raise ValueError(f"{symbol} AkShare 返回空数据")
            primary_days = set(pd.to_datetime(df["date"], errors="coerce").dt.date)
            missing_days = (expected_days or set()) - primary_days
            if not missing_days:
                return df, "akshare"

            reason = f"主源缺少 {len(missing_days)} 个预期交易日"
            logger.warning("{} {}，调用 baostock 补齐", symbol, reason)
            self._log_switch(symbol, start, end, "akshare", "baostock", reason)
            try:
                fallback = self._fetch_fallback_nonempty(symbol, start, end)
            except Exception as fallback_exc:
                logger.error("{} baostock 补全失败：{}", symbol, fallback_exc)
                self._log_switch(symbol, start, end, "baostock", "failed", str(fallback_exc))
                return df, "akshare"

            fallback_days = pd.to_datetime(fallback["date"], errors="coerce").dt.date
            supplement = fallback.loc[fallback_days.isin(missing_days)]
            if supplement.empty:
                return df, "akshare"
            merged = (
                pd.concat([df, supplement], ignore_index=True)
                .drop_duplicates(subset="date", keep="first")
                .sort_values("date")
                .reset_index(drop=True)
            )
            return merged, "akshare+baostock"
        except Exception as exc:
            logger.warning(
                "{} AkShare 主源失败（{}），切换 baostock 补源",
                symbol,
                type(exc).__name__,
            )
            self._log_switch(symbol, start, end, "akshare", "baostock", str(exc))

            try:
                df = self._fetch_fallback_nonempty(symbol, start, end)
                return df, "baostock"
            except Exception as fallback_exc:
                logger.error(
                    "{} baostock 补源也失败：{}",
                    symbol,
                    fallback_exc,
                )
                self._log_switch(symbol, start, end, "baostock", "failed", str(fallback_exc))
                raise RuntimeError(
                    f"{symbol} 双源均失败：primary={exc!r}, fallback={fallback_exc!r}"
                ) from fallback_exc

    def _fetch_fallback_nonempty(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """请求补源，并将空结果统一转换为补源失败。"""
        df = self.fallback.fetch_daily(symbol, start, end)
        if df.empty:
            raise ValueError(f"{symbol} baostock 返回空数据")
        return df

    def _log_switch(
        self,
        symbol: str,
        start: date,
        end: date,
        from_source: str,
        to_source: str,
        reason: str,
    ) -> None:
        """记录切换事件到 JSONL 日志。"""
        entry = {
            "timestamp": datetime.now().isoformat(),
            "symbol": symbol,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "from": from_source,
            "to": to_source,
            "reason": reason,
        }
        with self._switch_log.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def close(self) -> None:
        """释放资源；logout 是补源的可选能力，不属于日线拉取接口。"""
        logout = getattr(self.fallback, "logout", None)
        if callable(logout):
            logout()
