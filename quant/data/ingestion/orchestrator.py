"""主备编排：AkShare 主源优先，失败自动切换 baostock 补源。

编排策略：
1. 尝试 AkShare/新浪主源
2. 主源失败（异常或空数据）→ 记录切换日志 → 尝试 baostock 补源
3. baostock 也失败 → 尝试腾讯历史日线兜底
4. 所有可用源都失败 → 抛出异常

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
from quant.data.ingestion.optional_daily import configured
from quant.data.ingestion.tencent_adapter import TencentAdapter


class EmptyDailyData(ValueError):
    """数据源可正常访问，但该区间没有 K 线（停牌或尚未发布）。"""


class NoDailyDataError(RuntimeError):
    """所有可达数据源都确认无该区间日线，区别于抓取故障。"""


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
        tencent: DailySource | None = None,
    ) -> None:
        production_defaults = primary is None and fallback is None and tencent is None
        self.primary = primary or AkShareAdapter()
        self.fallback = fallback or BaostockAdapter()
        # 显式注入主备源通常是单元测试或对照任务，不隐式访问第三个外网源。
        self.tencent = TencentAdapter() if production_defaults else tencent
        self.extra = configured() if production_defaults else {}
        self.log_dir = log_dir or Path("logs")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._switch_log = self.log_dir / "source_switches.jsonl"

    def _all_sources_responded_empty(self, fallback_exc: Exception, tencent_exc: Exception) -> bool:
        """最后一个可达源正常返回空数据，说明当日确实没有 K 线。"""
        if isinstance(tencent_exc, EmptyDailyData):
            return True
        return self.tencent is None and isinstance(fallback_exc, EmptyDailyData)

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
                raise EmptyDailyData(f"{symbol} AkShare 返回空数据")
            primary_days = set(pd.to_datetime(df["date"], errors="coerce").dt.date)
            missing_days = (expected_days or set()) - primary_days
            if not missing_days:
                return df, "akshare"

            reason = f"主源缺少 {len(missing_days)} 个预期交易日"
            logger.warning("{} {}，调用 baostock 补齐", symbol, reason)
            self._log_switch(symbol, start, end, "akshare", "baostock", reason)
            fallback_source = "baostock"
            try:
                fallback = self._fetch_fallback_nonempty(symbol, start, end)
            except Exception as fallback_exc:
                logger.error("{} baostock 补全失败：{}", symbol, fallback_exc)
                if self.tencent is None:
                    self._log_switch(symbol, start, end, "baostock", "failed", str(fallback_exc))
                    return df, "akshare"
                try:
                    fallback = self._fetch_tencent_nonempty(symbol, start, end)
                    fallback_source = "tencent"
                    self._log_switch(symbol, start, end, "baostock", "tencent", str(fallback_exc))
                except Exception as tencent_exc:
                    logger.error("{} 腾讯补全也失败：{}", symbol, tencent_exc)
                    supplement_result = self._extra_daily(symbol, start, end, tencent_exc)
                    if supplement_result is None:
                        return df, "akshare"
                    fallback, fallback_source = supplement_result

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
            return merged, f"akshare+{fallback_source}"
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
                logger.error("{} baostock 补源也失败：{}", symbol, fallback_exc)
                if self.tencent is None:
                    self._log_switch(symbol, start, end, "baostock", "failed", str(fallback_exc))
                    raise RuntimeError(
                        f"{symbol} 双源均失败：primary={exc!r}, fallback={fallback_exc!r}"
                    ) from fallback_exc

                logger.warning("{} 切换腾讯历史日线兜底", symbol)
                try:
                    df = self._fetch_tencent_nonempty(symbol, start, end)
                except Exception as tencent_exc:
                    logger.error("{} 腾讯兜底也失败：{}", symbol, tencent_exc)
                    alternate = self._extra_daily(symbol, start, end, tencent_exc)
                    if alternate is not None:
                        return alternate
                    if self._all_sources_responded_empty(fallback_exc, tencent_exc):
                        # 停牌或复牌当日 K 线尚未发布：不是抓取故障，交由上层按空数据跳过。
                        raise NoDailyDataError(
                            f"{symbol} 各可达数据源均无 {start} ~ {end} 日线（可能停牌或尚未发布）"
                        ) from tencent_exc
                    raise RuntimeError(
                        f"{symbol} 三源均失败：primary={exc!r}, "
                        f"fallback={fallback_exc!r}, tencent={tencent_exc!r}"
                    ) from tencent_exc
                self._log_switch(symbol, start, end, "baostock", "tencent", str(fallback_exc))
                return df, "tencent"

    def _extra_daily(self, symbol: str, start: date, end: date, error: Exception):
        previous = "tencent"
        reason = str(error)
        for name, source in self.extra.items():
            if source.disabled:
                continue
            self._log_switch(symbol, start, end, previous, name, reason)
            previous = name
            try:
                frame = source.fetch_daily(symbol, start, end)
                if not frame.empty:
                    return frame, name
                reason = "empty"
            except RuntimeError as exc:
                reason = str(exc)
        self._log_switch(symbol, start, end, previous, "failed", reason)
        return None

    def _fetch_fallback_nonempty(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """请求补源，并将空结果统一转换为补源失败。"""
        df = self.fallback.fetch_daily(symbol, start, end)
        if df.empty:
            raise EmptyDailyData(f"{symbol} baostock 返回空数据")
        return df

    def _fetch_tencent_nonempty(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        if self.tencent is None:
            raise RuntimeError("未配置腾讯兜底源")
        df = self.tencent.fetch_daily(symbol, start, end)
        if df.empty:
            raise EmptyDailyData(f"{symbol} 腾讯返回空数据")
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
