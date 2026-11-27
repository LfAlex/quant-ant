"""回测模块。"""

from quant.backtest.anchor import (
    AnchorBacktest,
    AnchorConfig,
    AnchorDiagnostics,
    AnchorGateError,
    AnchorResult,
    AnchorTrade,
    RebalanceRecord,
    run_anchor,
)
from quant.backtest.engine import BacktestEngine, BacktestResult, Strategy, TradeRecord
from quant.backtest.hit_tracking import (
    HORIZONS,
    HitBackfillResult,
    HitTrackingSettings,
    backfill_hit_tracking,
    compute_hit_tracking,
    hit_rate_summary,
    hit_rate_timeseries,
    load_hit_tracking,
    store_hit_tracking,
    update_signal_hits,
)
from quant.backtest.performance import PerformanceCalculator, PerformanceMetrics

__all__ = [
    "AnchorBacktest",
    "AnchorConfig",
    "AnchorDiagnostics",
    "AnchorGateError",
    "AnchorResult",
    "AnchorTrade",
    "RebalanceRecord",
    "run_anchor",
    "BacktestEngine",
    "BacktestResult",
    "TradeRecord",
    "Strategy",
    "PerformanceCalculator",
    "PerformanceMetrics",
    "HORIZONS",
    "HitBackfillResult",
    "HitTrackingSettings",
    "backfill_hit_tracking",
    "compute_hit_tracking",
    "hit_rate_summary",
    "hit_rate_timeseries",
    "load_hit_tracking",
    "store_hit_tracking",
    "update_signal_hits",
]
