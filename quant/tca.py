"""交易成本分析（票 44）：逐笔记录、日/周聚合与来源隔离。

滑点符号统一为“正数 = 不利成本”：买入成交价高于基准价、卖出成交价低于
基准价均为正。缺失字段保持 NULL，聚合时按可用样本计算，不补零。

`source=paper/replay` 只能用于程序行为校准；只有 `source=live` 的统计才可
表述为真实市场成交质量。
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, Protocol

from quant.core.db import get_conn

if TYPE_CHECKING:
    from quant.trading.oms import OmsOrder

TCA_SOURCES = ("paper", "live", "replay")
BENCHMARK_KINDS = ("prev_close", "open", "signal_close", "arrival")
PERIODS = ("daily", "weekly")
SOURCE_SCOPES = {
    "paper": "程序行为校准",
    "live": "真实成交质量",
    "replay": "历史重放校准",
}
DISCLAIMER = (
    "仿真/回放 TCA 仅用于校准程序行为，不代表真实市场成交质量；"
    "真实成交质量仅统计 source=live 的记录。"
)
CONFIDENCE_SAMPLE_FLOOR = 30
LOW_SAMPLE_FLOOR = 10


class TcaError(ValueError):
    """TCA 参数或数据错误。"""


@dataclass(frozen=True)
class TcaRecord:
    """单笔订单的 TCA 记录。"""

    order_id: str
    trade_date: date
    symbol: str
    side: str
    source: str
    benchmark_kind: str
    planned_price: float
    order_quantity: int
    avg_fill_price: float | None = None
    filled_quantity: int = 0
    slippage: float | None = None
    latency_ms: float | None = None
    participation_rate: float | None = None
    market_state: str | None = None
    strategy_id: int | None = None

    @property
    def fill_rate(self) -> float:
        return self.filled_quantity / self.order_quantity

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "trade_date": self.trade_date.isoformat(),
            "symbol": self.symbol,
            "side": self.side,
            "source": self.source,
            "benchmark_kind": self.benchmark_kind,
            "planned_price": self.planned_price,
            "avg_fill_price": self.avg_fill_price,
            "order_quantity": self.order_quantity,
            "filled_quantity": self.filled_quantity,
            "fill_rate": self.fill_rate,
            "slippage": self.slippage,
            "slippage_bps": self.slippage * 1e4 if self.slippage is not None else None,
            "latency_ms": self.latency_ms,
            "participation_rate": self.participation_rate,
            "market_state": self.market_state,
            "strategy_id": self.strategy_id,
        }


def _side_value(side: Any) -> str:
    value = getattr(side, "value", side)
    normalized = str(value).lower()
    if normalized not in ("buy", "sell"):
        raise TcaError(f"未知订单方向：{side!r}")
    return normalized


def compute_slippage(
    side: Any,
    planned_price: float,
    avg_fill_price: float,
) -> float:
    """实现缺口：正数表示买贵/卖便宜（不利成本）。"""
    planned = float(planned_price)
    filled = float(avg_fill_price)
    if planned <= 0 or not math.isfinite(planned):
        raise TcaError(f"基准价必须为正，当前 {planned_price!r}")
    if filled <= 0 or not math.isfinite(filled):
        raise TcaError(f"成交均价必须为正，当前 {avg_fill_price!r}")
    if _side_value(side) == "buy":
        return (filled - planned) / planned
    return (planned - filled) / planned


def select_benchmark_price(
    kind: str,
    *,
    prev_close: float | None = None,
    open_price: float | None = None,
    signal_close: float | None = None,
    arrival_price: float | None = None,
) -> float:
    """按基准类型取价；缺失或非正数时报错，不回退其他价格。"""
    if kind not in BENCHMARK_KINDS:
        raise TcaError(f"未知基准价类型 {kind!r}，可选：{list(BENCHMARK_KINDS)}")
    candidates = {
        "prev_close": prev_close,
        "open": open_price,
        "signal_close": signal_close,
        "arrival": arrival_price,
    }
    price = candidates[kind]
    if price is None or not math.isfinite(float(price)) or float(price) <= 0:
        raise TcaError(f"基准价 {kind} 缺失或非法：{price!r}")
    return float(price)


def build_record(
    *,
    order_id: str,
    trade_date: date,
    symbol: str,
    side: Any,
    source: str,
    benchmark_kind: str,
    planned_price: float,
    order_quantity: int,
    avg_fill_price: float | None = None,
    filled_quantity: int = 0,
    latency_ms: float | None = None,
    market_volume: float | None = None,
    participation_rate: float | None = None,
    market_state: str | None = None,
    strategy_id: int | None = None,
) -> TcaRecord:
    """构造记录并计算滑点/成交量占比；缺失值保持 None。"""
    if source not in TCA_SOURCES:
        raise TcaError(f"未知来源 {source!r}，可选：{list(TCA_SOURCES)}")
    if benchmark_kind not in BENCHMARK_KINDS:
        raise TcaError(f"未知基准价类型 {benchmark_kind!r}，可选：{list(BENCHMARK_KINDS)}")
    if str(order_id).strip() == "":
        raise TcaError("订单号不能为空")
    if order_quantity <= 0:
        raise TcaError(f"订单数量必须为正，当前 {order_quantity}")
    if filled_quantity < 0 or filled_quantity > order_quantity:
        raise TcaError(f"成交数量 {filled_quantity} 必须在 [0, {order_quantity}] 内")
    if latency_ms is not None and latency_ms < 0:
        raise TcaError(f"延迟不能为负，当前 {latency_ms}")

    normalized_side = _side_value(side)
    planned = float(planned_price)
    if planned <= 0 or not math.isfinite(planned):
        raise TcaError(f"计划价必须为正，当前 {planned_price!r}")

    if participation_rate is None and market_volume is not None:
        if market_volume <= 0:
            raise TcaError(f"市场成交量必须为正，当前 {market_volume}")
        participation_rate = filled_quantity / float(market_volume)
    if participation_rate is not None and not 0 <= participation_rate <= 1:
        raise TcaError(f"成交量占比必须在 [0, 1] 内，当前 {participation_rate}")

    slippage = None
    if avg_fill_price is not None:
        slippage = compute_slippage(normalized_side, planned, avg_fill_price)
    if filled_quantity > 0 and avg_fill_price is None:
        raise TcaError("有成交数量时必须提供成交均价")

    return TcaRecord(
        order_id=str(order_id),
        trade_date=trade_date,
        symbol=symbol,
        side=normalized_side,
        source=source,
        benchmark_kind=benchmark_kind,
        planned_price=planned,
        order_quantity=int(order_quantity),
        avg_fill_price=float(avg_fill_price) if avg_fill_price is not None else None,
        filled_quantity=int(filled_quantity),
        slippage=slippage,
        latency_ms=float(latency_ms) if latency_ms is not None else None,
        participation_rate=(float(participation_rate) if participation_rate is not None else None),
        market_state=market_state,
        strategy_id=strategy_id,
    )


class TcaStore(Protocol):
    def save(self, record: TcaRecord) -> None: ...

    def load(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        source: str | None = None,
    ) -> list[TcaRecord]: ...


class InMemoryTcaStore:
    def __init__(self) -> None:
        self._records: dict[tuple[str, str], TcaRecord] = {}

    def save(self, record: TcaRecord) -> None:
        self._records[(record.order_id, record.source)] = record

    def load(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        source: str | None = None,
    ) -> list[TcaRecord]:
        return [
            record
            for record in sorted(
                self._records.values(),
                key=lambda item: (item.trade_date, item.order_id, item.source),
            )
            if _in_range(record, start, end, source)
        ]


class PgTcaStore:
    """PostgreSQL `tca_record` 读写。"""

    _COLUMNS = (
        "order_id, trade_date, symbol, side, source, benchmark_kind, "
        "planned_price, avg_fill_price, order_quantity, filled_quantity, "
        "slippage, latency_ms, participation_rate, market_state, strategy_id"
    )

    def save(self, record: TcaRecord) -> None:
        with get_conn() as conn:
            conn.execute(
                f"""
                INSERT INTO tca_record ({self._COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (order_id, source) DO UPDATE SET
                    trade_date = EXCLUDED.trade_date,
                    symbol = EXCLUDED.symbol,
                    side = EXCLUDED.side,
                    benchmark_kind = EXCLUDED.benchmark_kind,
                    planned_price = EXCLUDED.planned_price,
                    avg_fill_price = EXCLUDED.avg_fill_price,
                    order_quantity = EXCLUDED.order_quantity,
                    filled_quantity = EXCLUDED.filled_quantity,
                    slippage = EXCLUDED.slippage,
                    latency_ms = EXCLUDED.latency_ms,
                    participation_rate = EXCLUDED.participation_rate,
                    market_state = EXCLUDED.market_state,
                    strategy_id = EXCLUDED.strategy_id,
                    updated_at = now()
                """,
                (
                    record.order_id,
                    record.trade_date,
                    record.symbol,
                    record.side,
                    record.source,
                    record.benchmark_kind,
                    record.planned_price,
                    record.avg_fill_price,
                    record.order_quantity,
                    record.filled_quantity,
                    record.slippage,
                    record.latency_ms,
                    record.participation_rate,
                    record.market_state,
                    record.strategy_id,
                ),
            )

    def load(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        source: str | None = None,
    ) -> list[TcaRecord]:
        with get_conn() as conn:
            return load_tca_records(conn, start=start, end=end, source=source)


def load_tca_records(
    conn: Any,
    *,
    start: date | None = None,
    end: date | None = None,
    source: str | None = None,
) -> list[TcaRecord]:
    sql = f"SELECT {PgTcaStore._COLUMNS} FROM tca_record WHERE true"
    params: list[Any] = []
    if start is not None:
        sql += " AND trade_date >= %s"
        params.append(start)
    if end is not None:
        sql += " AND trade_date <= %s"
        params.append(end)
    if source is not None:
        sql += " AND source = %s"
        params.append(source)
    sql += " ORDER BY trade_date, order_id, source"
    rows = conn.execute(sql, tuple(params)).fetchall()
    return [_record_from_row(row) for row in rows]


def _record_from_row(row: Any) -> TcaRecord:
    return TcaRecord(
        order_id=row[0],
        trade_date=row[1],
        symbol=row[2],
        side=row[3],
        source=row[4],
        benchmark_kind=row[5],
        planned_price=float(row[6]),
        avg_fill_price=float(row[7]) if row[7] is not None else None,
        order_quantity=int(row[8]),
        filled_quantity=int(row[9]),
        slippage=float(row[10]) if row[10] is not None else None,
        latency_ms=float(row[11]) if row[11] is not None else None,
        participation_rate=float(row[12]) if row[12] is not None else None,
        market_state=row[13],
        strategy_id=int(row[14]) if row[14] is not None else None,
    )


class TcaRecorder:
    """把 OMS 订单写入 TCA 存储。"""

    def __init__(self, store: TcaStore, *, source: str = "paper") -> None:
        if source not in TCA_SOURCES:
            raise TcaError(f"未知来源 {source!r}，可选：{list(TCA_SOURCES)}")
        self.store = store
        self.source = source

    def record_order(
        self,
        order: OmsOrder,
        *,
        trade_date: date,
        planned_price: float,
        benchmark_kind: str,
        latency_ms: float | None = None,
        market_volume: float | None = None,
        market_state: str | None = None,
        strategy_id: int | None = None,
    ) -> TcaRecord:
        record = build_record(
            order_id=order.order_id,
            trade_date=trade_date,
            symbol=order.symbol,
            side=order.side,
            source=self.source,
            benchmark_kind=benchmark_kind,
            planned_price=planned_price,
            order_quantity=order.quantity,
            avg_fill_price=order.avg_price,
            filled_quantity=order.filled_quantity,
            latency_ms=latency_ms,
            market_volume=market_volume,
            market_state=market_state,
            strategy_id=strategy_id,
        )
        self.store.save(record)
        return record


def aggregate_records(
    records: Iterable[TcaRecord],
    *,
    period: str = "daily",
    start: date | None = None,
    end: date | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    """按日/周聚合；各类指标只使用非 NULL 样本。"""
    if period not in PERIODS:
        raise TcaError(f"未知聚合周期 {period!r}，可选：{list(PERIODS)}")
    if source is not None and source not in TCA_SOURCES:
        raise TcaError(f"未知来源 {source!r}，可选：{list(TCA_SOURCES)}")
    selected = [record for record in records if _in_range(record, start, end, source)]
    selected.sort(key=lambda item: (item.trade_date, item.order_id, item.source))

    groups: dict[str, list[TcaRecord]] = {}
    for record in selected:
        groups.setdefault(_period_label(record.trade_date, period), []).append(record)

    metrics = _summarize(selected)
    sources = sorted({record.source for record in selected})
    effective_source = source or (sources[0] if len(sources) == 1 else None)
    scope = (
        SOURCE_SCOPES[effective_source]
        if effective_source
        else "混合来源（不可作为单一成交质量结论）"
    )
    is_live = effective_source == "live"
    date_values = [record.trade_date for record in selected]
    period_start = start or (min(date_values) if date_values else None)
    period_end = end or (max(date_values) if date_values else None)

    return {
        "period_type": period,
        "period": {
            "start": period_start.isoformat() if period_start else None,
            "end": period_end.isoformat() if period_end else None,
            "group_by": period,
        },
        "source": effective_source,
        "sources": sources,
        "scope": scope,
        "is_real_execution_quality": is_live,
        "metrics": metrics,
        "buckets": [
            {"period": label, **_summarize(group)} for label, group in sorted(groups.items())
        ],
        "by_source": {
            item: {
                "scope": SOURCE_SCOPES[item],
                "is_real_execution_quality": item == "live",
                **_summarize([r for r in selected if r.source == item]),
            }
            for item in sources
        },
        "confidence": _confidence(metrics, effective_source, sources),
        "disclaimer": DISCLAIMER,
    }


def _period_label(trade_date: date, period: str) -> str:
    if period == "daily":
        return trade_date.isoformat()
    iso = trade_date.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _in_range(
    record: TcaRecord,
    start: date | None,
    end: date | None,
    source: str | None,
) -> bool:
    if start is not None and record.trade_date < start:
        return False
    if end is not None and record.trade_date > end:
        return False
    return source is None or record.source == source


def _summarize(records: list[TcaRecord]) -> dict[str, Any]:
    total_ordered = sum(record.order_quantity for record in records)
    total_filled = sum(record.filled_quantity for record in records)
    slippages = [record.slippage for record in records if record.slippage is not None]
    latencies = [record.latency_ms for record in records if record.latency_ms is not None]
    participations = [
        record.participation_rate for record in records if record.participation_rate is not None
    ]
    return {
        "n_orders": len(records),
        "n_filled": sum(1 for record in records if record.filled_quantity > 0),
        "fill_rate": total_filled / total_ordered if total_ordered > 0 else None,
        "slippage_mean_bps": (statistics.fmean(slippages) * 1e4 if slippages else None),
        "slippage_std_bps": (statistics.stdev(slippages) * 1e4 if len(slippages) >= 2 else None),
        "slippage_p50_bps": (_percentile(slippages, 0.50) * 1e4 if slippages else None),
        "latency_p50_ms": _percentile(latencies, 0.50) if latencies else None,
        "latency_p90_ms": _percentile(latencies, 0.90) if latencies else None,
        "latency_p99_ms": _percentile(latencies, 0.99) if latencies else None,
        "participation_mean": (statistics.fmean(participations) if participations else None),
        "samples": {
            "slippage": len(slippages),
            "latency": len(latencies),
            "participation": len(participations),
        },
    }


def _percentile(values: list[float], q: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    return ordered[lower] * (upper - position) + ordered[upper] * (position - lower)


def _confidence(
    metrics: Mapping[str, Any],
    source: str | None,
    sources: list[str],
) -> dict[str, Any]:
    samples = metrics.get("samples") or {}
    n = int(samples.get("slippage") or 0)
    if n < LOW_SAMPLE_FLOOR:
        level = "low"
        note = f"滑点样本量 {n} < {LOW_SAMPLE_FLOOR}，结论不稳定，仅供参考。"
    elif n < CONFIDENCE_SAMPLE_FLOOR:
        level = "medium"
        note = (
            f"滑点样本量 {n} 介于 {LOW_SAMPLE_FLOOR}–"
            f"{CONFIDENCE_SAMPLE_FLOOR - 1}，需更多成交验证。"
        )
    else:
        level = "ok"
        note = f"滑点样本量 {n} ≥ {CONFIDENCE_SAMPLE_FLOOR}，统计相对稳定。"

    if source == "live":
        note += " 当前为实盘来源，可表述为真实成交质量。"
    elif source is not None:
        note += f" 当前来源 {source}，仅反映{SOURCE_SCOPES[source]}，不代表真实成交质量。"
    elif len(sources) > 1:
        note += " 当前为混合来源，禁止将仿真结论表述为真实成交质量。"

    return {
        "sample_size": n,
        "level": level,
        "note": note,
        "is_real_execution_quality": source == "live",
    }


def format_summary_table(report: Mapping[str, Any]) -> str:
    """CLI 文本表：总览 + 分周期。"""
    metrics = report.get("metrics") or {}
    scope = report.get("scope") or ""
    header = (
        f"TCA {report.get('period_type')} | 来源 {report.get('source') or '全部'} "
        f"| {scope} | 真实成交质量={report.get('is_real_execution_quality')}"
    )
    column = (
        f"{'周期':<12}{'订单':>6}{'成交率':>10}{'滑点均值bps':>14}"
        f"{'滑点波动bps':>14}{'延迟p50':>10}{'延迟p90':>10}"
    )
    lines = [header, column, "-" * len(column)]

    def _fmt(value: Any, pattern: str) -> str:
        return pattern.format(value) if value is not None else "—"

    def _row(label: str, bucket: Mapping[str, Any]) -> str:
        return (
            f"{label:<12}"
            f"{bucket.get('n_orders', 0):>6}"
            f"{_fmt(bucket.get('fill_rate'), '{:.2%}'):>10}"
            f"{_fmt(bucket.get('slippage_mean_bps'), '{:+.2f}'):>14}"
            f"{_fmt(bucket.get('slippage_std_bps'), '{:.2f}'):>14}"
            f"{_fmt(bucket.get('latency_p50_ms'), '{:.1f}'):>10}"
            f"{_fmt(bucket.get('latency_p90_ms'), '{:.1f}'):>10}"
        )

    lines.append(_row("全部", metrics))
    for bucket in report.get("buckets") or []:
        lines.append(_row(str(bucket.get("period")), bucket))
    confidence = report.get("confidence") or {}
    lines.append(f"置信：{confidence.get('level')} — {confidence.get('note')}")
    lines.append(str(report.get("disclaimer") or DISCLAIMER))
    return "\n".join(lines)
