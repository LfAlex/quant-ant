"""阈值可满足性体检的数据侧：把落盘因子值 + DB 行情截面喂给 `quant.strategy.feasibility`。

与主链路 `signals()` 同口径：宇宙取 `stock` 表当日在册标的，meta 由 `_build_meta`
（日线 + 复权 + 状态）构建，因子约束读**原始落盘值**。任何一环缺数据都判为
`not_measured`（未测量 ≠ 通过），调用方不得把它当成体检合格。

当日交集为 0 时还会用回看窗复核（`measure_window`）：窗内**常态**能出榜 ⇒ 行情状态；
窗内几乎天天空 ⇒ 才是配置写死。省掉「形态类因子当天没形态就拒绝激活」的误杀，
同时不让「60 天里只出过 1 天 1 只」这种实际常空的配置蒙混过关。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.factor.storage import load_factor_values
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings
from quant.strategy.config import StrategyConfig
from quant.strategy.feasibility import (
    VERDICT_INFEASIBLE,
    VERDICT_NOT_MEASURED,
    FeasibilityReport,
    assess_threshold_feasibility,
    constraint_specs,
    measure_window,
    refine_with_window,
)

DEFAULT_WINDOW_DAYS = 60


def latest_trade_date(conn: Connection, *, today: date | None = None) -> date:
    """今天及之前最近的开市日；日历表为空时退回今天。"""
    reference = today or date.today()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date <= %s",
            (reference,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else reference


def _normalize_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """因子面板 → date × symbol(str) 数值面板。"""
    if frame.empty:
        return frame
    out = frame.copy()
    out.index = pd.Index(pd.to_datetime(out.index.to_series(), errors="coerce").dt.date)
    out.columns = pd.Index([str(column) for column in out.columns])
    out = out[~out.index.duplicated(keep="last")].sort_index()
    columns = {column: pd.to_numeric(out[column], errors="coerce") for column in out.columns}
    return pd.DataFrame(columns, index=out.index)


@dataclass
class FeasibilityInputs:
    trade_date: date
    meta: pd.DataFrame = field(default_factory=pd.DataFrame)
    meta_day: pd.DataFrame = field(default_factory=pd.DataFrame)
    factor_day: dict[str, pd.Series | None] = field(default_factory=dict)
    frames: dict[str, pd.DataFrame | None] = field(default_factory=dict)
    window_dates: list[date] = field(default_factory=list)
    blocker: str | None = None


class FeasibilityChecker:
    """按配置实测「硬过滤 + 因子阈值」还剩几只。"""

    def __init__(
        self,
        conn: Connection,
        *,
        data_dir: Path | str | None = None,
        settings: PipelineSettings | None = None,
        backend: DefaultBackend | None = None,
        window_days: int = DEFAULT_WINDOW_DAYS,
    ) -> None:
        self.conn = conn
        directory = Path(data_dir) if data_dir is not None else Path(get_settings().data_dir)
        self.backend = backend or DefaultBackend(conn, directory, settings)
        self.window_days = int(window_days)

    def inputs(self, config: StrategyConfig, td: date) -> FeasibilityInputs:
        symbols = [info.symbol for info in self.backend._trading_symbols(td)]
        if not symbols:
            return FeasibilityInputs(td, blocker=f"{td} 当日宇宙为空（日线/股票表没跑？）")

        start = td - timedelta(days=self.backend.settings.factor_lookback_days)
        meta = self.backend._build_meta(symbols, start, td)
        if meta.empty:
            return FeasibilityInputs(td, blocker=f"meta 在 {start}~{td} 为空")
        dates = sorted(set(meta.index.get_level_values("trade_date")))
        if td not in set(dates):
            return FeasibilityInputs(td, meta=meta, blocker=f"meta 缺少 {td} 截面")

        frames: dict[str, pd.DataFrame | None] = {}
        factor_day: dict[str, pd.Series | None] = {}
        for name in dict.fromkeys(spec[0] for spec in constraint_specs(config)):
            frame = _normalize_frame(
                load_factor_values(self.backend.data_dir, name, start=start, end=td)
            )
            frames[name] = frame if not frame.empty else None
            factor_day[name] = frame.loc[td] if frame is not None and td in frame.index else None

        return FeasibilityInputs(
            trade_date=td,
            meta=meta,
            meta_day=meta.xs(td, level="trade_date"),
            factor_day=factor_day,
            frames=frames,
            window_dates=dates[-self.window_days :] if self.window_days > 0 else [td],
        )

    def check(
        self,
        config: StrategyConfig,
        trade_date: date | None = None,
    ) -> FeasibilityReport:
        td = trade_date or latest_trade_date(self.conn)
        data = self.inputs(config, td)
        if data.blocker is not None:
            return _not_measured(config, td, reason=data.blocker)

        report = assess_threshold_feasibility(config, data.meta_day, data.factor_day, trade_date=td)
        if report.verdict == VERDICT_INFEASIBLE:
            stats = measure_window(config, data.meta, data.frames, data.window_dates)
            report = refine_with_window(report, stats)
        return report


def _not_measured(config: StrategyConfig, trade_date: date, *, reason: str) -> FeasibilityReport:
    return FeasibilityReport(
        config_name=config.name,
        trade_date=trade_date,
        verdict=VERDICT_NOT_MEASURED,
        universe=0,
        candidates=0,
        final=0,
        market_intersection=None,
        reasons=(f"{reason} ⇒ 无法满足性判定（未测量 ≠ 通过）",),
    )


def check_threshold_feasibility(
    conn: Connection,
    config: StrategyConfig,
    trade_date: date | None = None,
    *,
    data_dir: Path | str | None = None,
) -> FeasibilityReport:
    """票 53 验收 1 的入口：拿落盘因子值 + 当日 meta 实测阈值可满足性。

    与 `ConfigurableStrategy` 出榜同口径（原始因子值做硬约束，不做预处理）。
    """
    return FeasibilityChecker(conn, data_dir=data_dir).check(config, trade_date)
