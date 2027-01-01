"""M2 验收 CLI 编排：真实数据 → 300 锚点 + 验证九条 + 三配置对比。

数据不足时只输出缺失项清单，不生成 Anchored/九条伪结果。
报告固定写入 data/reports/m2_<snapshot>.json，含数据快照日与代码版本。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection

from quant.backtest.anchor import run_anchor
from quant.backtest.validation import (
    GateEvidence,
    M2Report,
    StrategyVersionRef,
    ValidationData,
    ValidationSettings,
    anchor_gate_evidence,
    run_m2_validation,
)
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.core.version import code_version
from quant.data.index_members import (
    CSI300,
    list_member_snapshots,
    load_index_daily,
    load_members,
)
from quant.factor.storage import load_factor_values
from quant.pipeline.backend import DefaultBackend, to_hfq_bars
from quant.strategy.config import StrategyConfig
from quant.strategy.factory import factory_configs
from quant.strategy.store import list_strategies


@dataclass
class ReadinessReport:
    """M2 数据就绪检查结果。"""

    ready: bool
    missing: list[str]
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return jsonable({"ready": self.ready, "missing": self.missing, "details": self.details})


def _daily_symbols(data_dir: Path) -> set[str]:
    root = data_dir / "daily"
    if not root.exists():
        return set()
    return {
        path.stem.removeprefix("symbol=")
        for year_dir in root.glob("year=*")
        for path in year_dir.glob("symbol=*.parquet")
    }


def _listed_symbols(conn: Connection, end: date) -> set[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol FROM stock WHERE list_date <= %s", (end,))
        return {str(row[0]) for row in cur.fetchall()}


def assess_data_readiness(
    conn: Connection,
    configs: Sequence[StrategyConfig],
    data_dir: Path | str,
    start: date,
    end: date,
    *,
    coverage_threshold: float = 0.9,
    universe_symbols: Iterable[str] | None = None,
) -> ReadinessReport:
    """检查锚点/九条所需的最小数据面，缺失项逐条列出。"""
    root = Path(data_dir)
    missing: list[str] = []
    details: dict[str, Any] = {}

    snapshots = list_member_snapshots(root)
    details["member_snapshots"] = [day.isoformat() for day in snapshots]
    if not snapshots:
        missing.append("指数成分快照为空（先运行 scripts/ingest_index_members.py）")
    elif snapshots[0] > start:
        missing.append(f"成分快照起始 {snapshots[0]} 晚于回测开始 {start}")

    benchmark_code = configs[0].backtest.benchmark if configs else CSI300
    benchmark = load_index_daily(root, benchmark_code)
    if benchmark is None or benchmark.empty:
        missing.append(f"基准指数日线缺失（{benchmark_code}）")
        details["benchmark_last"] = None
    else:
        window = benchmark[(benchmark["trade_date"] >= start) & (benchmark["trade_date"] <= end)]
        details["benchmark_last"] = (
            max(window["trade_date"]).isoformat() if not window.empty else None
        )
        if window.empty:
            missing.append(f"基准指数日线在 {start}~{end} 无数据")

    factor_names = sorted({name for config in configs for name in config.factor_names})
    factor_last: dict[str, str | None] = {}
    for name in factor_names:
        values = load_factor_values(root, name, start=start, end=end)
        if values.empty:
            missing.append(f"因子 {name} 在 {start}~{end} 无落盘值")
            factor_last[name] = None
        else:
            factor_last[name] = max(values.index).isoformat()  # type: ignore[union-attr]
    details["factor_last"] = factor_last

    daily = _daily_symbols(root)
    members = load_members(root)
    member_symbols = set(members["symbol"]) if not members.empty else set()
    anchor_cov = len(member_symbols & daily) / len(member_symbols) if member_symbols else 0.0
    details["anchor_coverage"] = round(anchor_cov, 4)
    if member_symbols and anchor_cov < coverage_threshold:
        missing.append(f"沪深300 成分日线覆盖 {anchor_cov:.1%} < {coverage_threshold:.0%}")

    universe = set(universe_symbols) if universe_symbols is not None else _listed_symbols(conn, end)
    if universe:
        universe_cov = len(universe & daily) / len(universe)
        details["universe_symbols"] = len(universe)
        details["universe_coverage"] = round(universe_cov, 4)
        if universe_cov < coverage_threshold:
            missing.append(
                f"全市场日线覆盖 {universe_cov:.1%} < {coverage_threshold:.0%}"
                f"（{len(universe & daily)}/{len(universe)}）"
            )

    return ReadinessReport(ready=not missing, missing=missing, details=details)


@dataclass
class M2CliResult:
    """CLI 运行结果。"""

    status: str
    report_path: Path
    payload: dict[str, Any]
    m2: M2Report | None = None

    @property
    def exit_code(self) -> int:
        if self.status != "ok":
            return 2
        return 0 if self.m2 is not None and self.m2.passed else 1


def _snapshot_day(details: Mapping[str, Any], fallback: date) -> date:
    candidates: list[str] = []
    members = details.get("member_snapshots") or []
    if members:
        candidates.append(members[-1])
    benchmark_last = details.get("benchmark_last")
    if benchmark_last:
        candidates.append(str(benchmark_last))
    factor_last = details.get("factor_last") or {}
    candidates.extend(str(value) for value in factor_last.values() if value)
    if not candidates:
        return fallback
    return max(date.fromisoformat(value) for value in candidates)


def _quick_overrides() -> dict[str, Any]:
    return {
        "walk_forward_train_years": 1,
        "walk_forward_test_years": 1,
        "max_walk_forward_folds": 1,
        "plateau_offsets": (0.8, 1.2),
        "cost_multipliers": (0.5, 1.5),
        "capacity_caps": (0.05, 0.1, 0.3),
        "random_labels": 20,
        "cscv_blocks": 4,
    }


def _versions(conn: Connection, configs: Sequence[StrategyConfig]) -> dict[str, StrategyVersionRef]:
    latest: dict[str, StrategyVersionRef] = {}
    for item in list_strategies(conn, status="active"):
        if item.name in latest:
            continue
        latest[item.name] = StrategyVersionRef(
            strategy_id=item.strategy_id,
            version=item.version,
            config_hash=item.config.config_hash,
        )
    return {config.name: latest[config.name] for config in configs if config.name in latest}


def _write_report(output_dir: Path, snapshot: date, payload: Mapping[str, Any]) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"m2_{snapshot.isoformat()}.json"
    path.write_text(
        json.dumps(jsonable(dict(payload)), ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    return path


def run_m2_cli(
    conn: Connection,
    data_dir: Path | str = Path("data"),
    *,
    configs: Sequence[StrategyConfig] | None = None,
    start: date,
    end: date,
    output_dir: Path | str = Path("data/reports"),
    anchor_threshold: float = 0.95,
    quick: bool = False,
    parity: GateEvidence | None = None,
    version: str | None = None,
    universe_symbols: Iterable[str] | None = None,
) -> M2CliResult:
    """一条命令跑完锚点 + 九条 + 三配置对比；数据不足时只写缺失清单。"""
    resolved = list(configs) if configs is not None else factory_configs()
    root = Path(data_dir)
    out = Path(output_dir)
    stamp = datetime.now().isoformat(timespec="seconds")
    readiness = assess_data_readiness(
        conn, resolved, root, start, end, universe_symbols=universe_symbols
    )
    snapshot = _snapshot_day(readiness.details, date.today())
    base_payload: dict[str, Any] = {
        "generated_at": stamp,
        "code_version": version if version is not None else code_version(),
        "data_snapshot_date": snapshot.isoformat(),
        "data_snapshots": readiness.details,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "readiness": readiness.to_dict(),
    }

    if not readiness.ready:
        payload = {
            **base_payload,
            "status": "insufficient_data",
            "anchor": None,
            "validation": None,
            "config_comparison": [],
        }
        path = _write_report(out, snapshot, payload)
        logger.error("M2 数据不足，缺失 {} 项，报告：{}", len(readiness.missing), path)
        for item in readiness.missing:
            logger.error("  - {}", item)
        return M2CliResult(status="insufficient_data", report_path=path, payload=payload)

    backend = DefaultBackend(conn, root)
    symbols = backend._backtest_symbols(start, end)  # noqa: SLF001
    long = backend._load_long_prices(symbols, start, end)  # noqa: SLF001
    if long.empty:
        raise RuntimeError(f"{start}~{end} 无行情数据，就绪检查与实际读取不一致")
    bars = to_hfq_bars(long)
    meta = backend._build_meta(symbols, start, end, long=long)  # noqa: SLF001
    benchmark_frame = load_index_daily(root, resolved[0].backtest.benchmark)
    assert benchmark_frame is not None
    benchmark_window = benchmark_frame[
        (benchmark_frame["trade_date"] >= start) & (benchmark_frame["trade_date"] <= end)
    ]
    benchmark = pd.Series(
        numeric_series(benchmark_window["close"]).to_numpy(),
        index=pd.to_datetime(benchmark_window["trade_date"]),
        name="benchmark",
        dtype=float,
    ).sort_index()

    factor_names = sorted({name for config in resolved for name in config.factor_names})
    panels = {name: load_factor_values(root, name, start=start, end=end) for name in factor_names}
    members = load_members(root)

    anchor_result = run_anchor(
        bars,
        members,
        benchmark,
        start=start,
        end=end,
        benchmark_code=resolved[0].backtest.benchmark,
        correlation_threshold=anchor_threshold,
    )
    anchor_evidence = anchor_gate_evidence(anchor_result)

    data = ValidationData(
        factor_panels=panels,
        meta=meta,
        bars=bars,
        benchmark=benchmark,
    )
    overrides = _quick_overrides() if quick else {}
    settings = ValidationSettings.from_config(resolved[0], start=start, end=end, **overrides)
    versions = _versions(conn, resolved)
    m2 = run_m2_validation(
        resolved,
        data,
        settings,
        versions=versions,
        anchor=anchor_evidence,
        parity=parity,
        output_dir=out,
        conn=conn,
    )

    comparison = [
        {
            "name": report.config.name,
            "config_hash": report.config.config_hash,
            "version": report.version.to_dict() if report.version else None,
            "metrics": report.base.metrics_dict(),
            "checks": {key: check.status for key, check in report.checks.items()},
        }
        for report in m2.reports
    ]
    payload = {
        **base_payload,
        "status": "ok",
        "anchor": {
            "correlation": anchor_result.correlation,
            "threshold": anchor_result.config.correlation_threshold,
            "passed": anchor_result.passed,
            "summary": anchor_evidence.summary,
            "diagnostics": anchor_result.diagnostics.to_dict(),
        },
        "validation": m2.to_dict(),
        "config_comparison": comparison,
    }
    path = _write_report(out, snapshot, payload)
    logger.info("M2 报告已写入 {}（passed={}）", path, m2.passed)
    return M2CliResult(status="ok", report_path=path, payload=payload, m2=m2)
