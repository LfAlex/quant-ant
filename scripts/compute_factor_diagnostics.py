"""为已落盘的因子生成诊断产物（IC / 分层 / 衰减 / 滚动 / 参数高原）。

诊断读取的是日终管线写出的 data/factors/<name>/ 因子值，不重新计算因子值本身。
用法：
    python -m scripts.compute_factor_diagnostics --all-active
    python -m scripts.compute_factor_diagnostics --factor momentum_20 --factor rsi_14
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path

import pandas as pd

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.factor.diagnostics import (
    compute_decay_curve,
    compute_decile_returns,
    compute_ic,
    compute_ic_stats,
    compute_parameter_plateau,
    compute_rolling_diagnostics,
    store_diagnostics,
)
from quant.factor.engine import FactorData
from quant.factor.registry import get_factor_by_name
from quant.factor.storage import load_factor_values
from quant.pipeline.backend import DefaultBackend


def _active_factor_names(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM factor_registry WHERE status = 'active' ORDER BY name")
        return [str(row[0]) for row in cur.fetchall()]


def _pivot(long: pd.DataFrame, column: str) -> pd.DataFrame:
    if long.empty or column not in long.columns:
        return pd.DataFrame()
    panel = long.pivot(index="date", columns="symbol", values=column)
    panel.index = pd.to_datetime(panel.index)
    return panel.sort_index()


def _load_factor_func(func_name: str):
    module_path, _, attr = func_name.rpartition(".")
    if not module_path or not attr:
        return None
    module = importlib.import_module(module_path)
    func = getattr(module, attr, None)
    return func if callable(func) else None


def compute_one(conn, backend: DefaultBackend, data_dir, name: str, max_symbols: int) -> str:
    values = load_factor_values(data_dir, name)
    if values.empty:
        return "跳过：没有落盘因子值"
    values.index = pd.to_datetime(values.index)
    dates = [ts.date() for ts in values.index]
    start, end = min(dates), max(dates)
    symbols = list(values.columns)
    if max_symbols > 0:
        symbols = symbols[:max_symbols]
        values = values[symbols]

    long = backend._load_long_prices(symbols, start, end)
    hfq_close = _pivot(long, "hfq_close")
    if hfq_close.empty:
        return "跳过：没有后复权行情"
    raw_close = _pivot(long, "close")
    forward_returns = hfq_close.pct_change(1, fill_method=None).shift(-1)

    ic_series = compute_ic(values, forward_returns, method="spearman")
    ic_stats = compute_ic_stats(ic_series)
    decile = compute_decile_returns(values, hfq_close)
    decay = compute_decay_curve(values, hfq_close)
    rolling = compute_rolling_diagnostics(values, forward_returns)

    plateau = None
    spec = get_factor_by_name(conn, name)
    numeric_params = {
        key: value
        for key, value in (spec.params or {}).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    if spec is not None and numeric_params:
        func = _load_factor_func(spec.func_name)
        if func is not None:
            data = FactorData(hfq_close=hfq_close, raw_close=raw_close)
            param_name = next(iter(numeric_params))
            try:
                plateau = compute_parameter_plateau(
                    func,
                    data,
                    dict(spec.params),
                    param_name,
                    forward_returns=forward_returns,
                )
            except Exception as exc:  # noqa: BLE001 - 单因子参数高原失败不影响主诊断
                print(f"  [{name}] 参数高原跳过：{type(exc).__name__}: {exc}")

    store_diagnostics(
        data_dir,
        name,
        ic_stats,
        decile_returns=decile,
        decay_curve=decay,
        rolling_diag=rolling,
        parameter_plateau=plateau,
    )
    return (
        f"完成：IC 均值 {ic_stats.ic_mean:.4f}，IR {ic_stats.ir:.3f}，"
        f"有效截面 {ic_stats.n_periods} 期"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--factor", action="append", default=[], help="因子名，可重复")
    parser.add_argument("--all-active", action="store_true", help="处理全部 active 因子")
    parser.add_argument("--max-symbols", type=int, default=0, help="限制股票数（调试用）")
    args = parser.parse_args(argv)

    if not args.factor and not args.all_active:
        parser.error("需要 --factor 或 --all-active")

    settings = get_settings()
    data_dir = Path(settings.data_dir)
    with get_conn() as conn:
        names = args.factor or _active_factor_names(conn)
        backend = DefaultBackend(conn, data_dir)
        for name in names:
            print(f"[{name}] ...", flush=True)
            try:
                print(f"  {compute_one(conn, backend, data_dir, name, args.max_symbols)}")
            except Exception as exc:  # noqa: BLE001 - 单因子失败继续处理其余因子
                print(f"  失败：{type(exc).__name__}: {exc}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
