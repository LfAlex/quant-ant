"""复权引擎：由事件表推导调整系数，运行时计算 qfq/hfq 全序列。

架构铁律（ADR-0002）：库内只存原始价+事件，复权价一律自算。

事件类型：
- cash_div: 现金分红（每股派现）
- share_div: 送股（每股送股数）
- transfer: 转增（每股转增数）
- allotment: 配股（配股价 + 配股比例）

复权公式（f_e 为事件 e 的调整系数，除权日 ex_date 当日价格不再回溯该事件）：
- qfq（前复权）：以最新日期为基准，qfq_t = raw_t × ∏_{e: ex_date > t} f_e
- hfq（后复权）：以最早日期为基准，hfq_t = raw_t / ∏_{e: ex_date <= t} f_e
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import pandas as pd


class AdjustModeForbidden(ValueError):
    """回测/研究链路请求前复权：qfq 以窗口末根为锚点，结果随窗口漂移。"""

    code = "ADJUST_MODE_FORBIDDEN"


ADJUST_MODES = ("raw", "hfq", "qfq")


def ensure_adjust_mode(mode: str, *, allow_qfq: bool = False) -> str:
    """校验复权模式；qfq 仅展示层显式放行，回测与研究默认拒绝。"""
    if mode not in ADJUST_MODES:
        raise ValueError(f"adjust 参数必须为 raw/hfq/qfq，收到: {mode}")
    if mode == "qfq" and not allow_qfq:
        raise AdjustModeForbidden(
            "ADJUST_MODE_FORBIDDEN: 回测与因子研究禁用前复权(qfq)，请使用 hfq 或 raw"
        )
    return mode


@dataclass
class CorporateEvent:
    """除权除息事件。"""

    symbol: str
    ex_date: date
    event_type: str  # cash_div / share_div / transfer / allotment
    cash_per_share: Decimal = Decimal("0")  # 每股派现（元）
    share_ratio: Decimal = Decimal("0")  # 每股送/转股数
    alloc_price: Decimal | None = None  # 配股价（元）
    alloc_ratio: Decimal | None = None  # 配股比例
    announce_date: date | None = None
    source: str | None = None


def calculate_adjustment_factor(
    event: CorporateEvent,
    close_price_before_ex: Decimal,
) -> Decimal:
    """计算单个事件的调整系数。

    调整系数定义：调整后价格 = 调整前价格 / factor（对 qfq）
    或 调整后价格 = 调整前价格 * factor（对 hfq）

    - cash_div: factor = 1 - cash_per_share / close_price
    - share_div/transfer: factor = 1 / (1 + share_ratio)
    - allotment: factor = (close + alloc_ratio * alloc_price) / (close * (1 + alloc_ratio))
    """
    if event.event_type == "cash_div":
        if close_price_before_ex <= 0:
            raise ValueError(f"除权日前一日收盘价必须为正：{close_price_before_ex}")
        return Decimal("1") - event.cash_per_share / close_price_before_ex

    if event.event_type in ("share_div", "transfer"):
        return Decimal("1") / (Decimal("1") + event.share_ratio)

    if event.event_type == "allotment":
        if event.alloc_price is None or event.alloc_ratio is None:
            raise ValueError(f"配股事件缺少 alloc_price 或 alloc_ratio: {event}")
        if close_price_before_ex <= 0:
            raise ValueError(f"除权日前一日收盘价必须为正：{close_price_before_ex}")
        numerator = close_price_before_ex + event.alloc_ratio * event.alloc_price
        denominator = close_price_before_ex * (Decimal("1") + event.alloc_ratio)
        return numerator / denominator

    raise ValueError(f"未知事件类型: {event.event_type}")


class AdjustmentEngine:
    """复权引擎：给定原始价+事件表，计算 qfq/hfq 全序列。"""

    def __init__(self, events: list[CorporateEvent], *, allow_qfq: bool = False) -> None:
        self.events = sorted(events, key=lambda e: (e.symbol, e.ex_date))
        self.allow_qfq = allow_qfq
        self._events_by_symbol: dict[str, list[CorporateEvent]] = {}
        for event in self.events:
            self._events_by_symbol.setdefault(event.symbol, []).append(event)

    def adjust(self, symbol: str, raw_prices: pd.DataFrame, mode: str) -> pd.DataFrame:
        """按模式返回复权序列；qfq 需构造时显式 allow_qfq。"""
        ensure_adjust_mode(mode, allow_qfq=self.allow_qfq)
        if mode == "raw":
            return raw_prices.copy()
        if mode == "qfq":
            return self.calculate_qfq(symbol, raw_prices)
        return self.calculate_hfq(symbol, raw_prices)

    def _factor_by_date(
        self, prices: pd.DataFrame, events: list[CorporateEvent]
    ) -> dict[date, Decimal]:
        """按除权日归并调整系数；早于数据起点的事件跳过（已反映在首日原始价中）。"""
        dates = list(prices["date"])
        closes = [Decimal(str(value)) for value in prices["close"]]
        factors: dict[date, Decimal] = {}
        share_ratios: dict[date, Decimal] = {}
        for event in events:
            prev_close: Decimal | None = None
            for day, close in zip(dates, closes, strict=True):
                if day < event.ex_date:
                    prev_close = close
                else:
                    break
            if prev_close is None:
                continue
            if event.event_type in ("share_div", "transfer"):
                # 同日送股+转增必须合并股数后再折算，不能连乘
                share_ratios[event.ex_date] = (
                    share_ratios.get(event.ex_date, Decimal("0")) + event.share_ratio
                )
                continue
            factor = calculate_adjustment_factor(event, prev_close)
            factors[event.ex_date] = factors.get(event.ex_date, Decimal("1")) * factor
        for day, ratio in share_ratios.items():
            factors[day] = factors.get(day, Decimal("1")) / (Decimal("1") + ratio)
        return factors

    def calculate_qfq(self, symbol: str, raw_prices: pd.DataFrame) -> pd.DataFrame:
        """计算前复权价格序列（仅展示层可用）。

        raw_prices: DataFrame with columns [date, open, high, low, close, volume, amount]
        返回：增加 qfq_open, qfq_high, qfq_low, qfq_close 列
        """
        ensure_adjust_mode("qfq", allow_qfq=self.allow_qfq)
        result = raw_prices.copy()
        for col in ("open", "high", "low", "close"):
            result[f"qfq_{col}"] = result[col]
        if raw_prices.empty:
            return result

        events = self._events_by_symbol.get(symbol, [])
        if not events:
            return result

        result = result.sort_values("date").reset_index(drop=True)
        dates = list(result["date"])
        last = dates[-1]
        factors = self._factor_by_date(result, events)
        event_dates = sorted(day for day in factors if day <= last)
        suffix = [Decimal("1")] * (len(event_dates) + 1)
        for i in range(len(event_dates) - 1, -1, -1):
            suffix[i] = suffix[i + 1] * factors[event_dates[i]]

        multipliers = [Decimal("1")] * len(dates)
        idx = len(event_dates)
        for i in range(len(dates) - 1, -1, -1):
            while idx > 0 and event_dates[idx - 1] > dates[i]:
                idx -= 1
            multipliers[i] = suffix[idx]

        for col in ("open", "high", "low", "close"):
            result[f"qfq_{col}"] = [
                float(Decimal(str(raw)) * mult)
                for raw, mult in zip(result[col], multipliers, strict=True)
            ]
        return result

    def calculate_hfq(self, symbol: str, raw_prices: pd.DataFrame) -> pd.DataFrame:
        """计算后复权价格序列（首日价不变，其后价格按已发生事件系数上调）。

        raw_prices: DataFrame with columns [date, open, high, low, close, volume, amount]
        返回：增加 hfq_open, hfq_high, hfq_low, hfq_close 列
        """
        result = raw_prices.copy()
        for col in ("open", "high", "low", "close"):
            result[f"hfq_{col}"] = result[col]
        if raw_prices.empty:
            return result

        events = self._events_by_symbol.get(symbol, [])
        if not events:
            return result

        result = result.sort_values("date").reset_index(drop=True)
        dates = list(result["date"])
        first = dates[0]
        factors = self._factor_by_date(result, events)
        event_dates = sorted(day for day in factors if day >= first)

        multipliers = [Decimal("1")] * len(dates)
        idx = 0
        running = Decimal("1")
        for i, day in enumerate(dates):
            while idx < len(event_dates) and event_dates[idx] <= day:
                running *= factors[event_dates[idx]]
                idx += 1
            multipliers[i] = Decimal("1") / running

        for col in ("open", "high", "low", "close"):
            result[f"hfq_{col}"] = [
                float(Decimal(str(raw)) * mult)
                for raw, mult in zip(result[col], multipliers, strict=True)
            ]
        return result

    def validate_continuity(self, symbol: str, adjusted_prices: pd.DataFrame) -> bool:
        """验证复权后收益率连续性（除权日前后无跳变）。

        返回 True 表示通过，False 表示存在异常跳变。
        """
        if len(adjusted_prices) < 2:
            return True

        df = adjusted_prices.sort_values("date").reset_index(drop=True)
        close_col = "hfq_close" if "hfq_close" in df.columns else "qfq_close"
        returns = df[close_col].pct_change().dropna()

        # 检查是否有超过 50% 的单日收益率（异常跳变）
        return not (returns.abs() > 0.5).any()
