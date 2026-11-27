"""榜单幽灵行体检（票 57）：库里某策略某日的行数为什么会多于它自己的榜单。

`save_signals` 改成整集替换之前，重算一次发布就会把新旧两版榜单并起来——库里多出「已掉出榜单」
的行（实测 2026-10-30 多因子综合v1：库里 31 行、新榜 30 行、`sum(weight)=1.033323`）。本脚本
默认**只读**：按 `(策略, 日)` 分组，把「同一天被写入过多个 `created_at` 时刻」的分区列出来，
并与当日 `pipeline_run` 的 publish 明细对账；库里还有等权榜的「行数 × 权重 > 1」这种可证不自洽。

`--apply` 才写库：按天重算该日这些配置的榜单，用整集替换落回去（自动清掉幽灵行）。

用法：
  # 全库只看（不写）
  .venv/bin/python -m scripts.audit_signal_ghosts
  # 只看某一天
  .venv/bin/python -m scripts.audit_signal_ghosts --date 2026-10-30
  # 重算该日这些配置的榜单并整集替换落库
  .venv/bin/python -m scripts.audit_signal_ghosts --date 2026-10-30 --apply

退出码：0 = 既没有「可证多写」的分区，也没有「拿不出 publish 记录来证伪」的分区；
1 = 有这两类之一，或 `--apply` 之后有配置重算失败。
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.core.db import get_conn
from quant.pipeline.backend import DefaultBackend
from quant.pipeline.daily import PipelineSettings
from quant.pipeline.freshness import pipeline_steps
from quant.pipeline.reasons import augment_reason_codes
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.store import list_strategies, save_signals

WEIGHT_TOLERANCE = 1e-6  # 权重落库到 6 位小数；「行数×权重>1」的容差还要再乘行数


@dataclass(frozen=True)
class GhostPartition:
    """一个 `(策略, 交易日)` 分区的库内实况。"""

    strategy_id: int
    name: str
    trade_date: date
    rows: int
    publishes: int
    weight_sum: float
    uniform_weight: float | None
    board_rows: int | None

    @property
    def proven(self) -> bool:
        """能一口断言库里多写了行。

        有 publish 记录时**只**按行数比：等权启发式是它的劣化版，两个口径同时成立时
        拿劣化版去推翻精确版就会把「权重四舍五入累加」误报成幽灵行（实测 18 行 ×
        `0.055556` = 1.000008，库里与 publish 都是 18，本无多写）。
        拿不到 publish 记录时才退回等权启发式；容差按行数放大——每行权重存到 6 位小数，
        舍入误差是逐行累加的，31 行等权榜的合法上偏就有 3.1e-5，用固定 1e-6 必然假阳性。
        """
        if self.board_rows is not None:
            return self.rows > self.board_rows
        return self.uniform_weight is not None and (
            self.rows * self.uniform_weight > 1.0 + self.rows * WEIGHT_TOLERANCE
        )

    @property
    def verdict(self) -> str:
        """三个判定档：可证多写 / 无法证伪（当日没有 publish 记录可对） / 与 publish 记录一致。"""
        if self.proven:
            return "可证多写"
        if self.board_rows is None:
            return "无法证伪（当日无 publish 记录）"
        return "行数与 publish 记录一致（多次写入但榜没变宽）"

    @property
    def needs_attention(self) -> bool:
        """可证多写当然要清；拿不出 publish 记录来证伪的也算未完——未验证 ≠ 通过。"""
        return self.proven or self.board_rows is None

    def describe(self) -> str:
        weight = f"{self.uniform_weight:.6f}" if self.uniform_weight is not None else "不等权"
        board = "无 publish 记录" if self.board_rows is None else f"publish {self.board_rows} 条"
        return (
            f"{self.trade_date} {self.name}#{self.strategy_id}：库里 {self.rows} 行｜"
            f"{self.publishes} 个写入时刻｜sum(weight)={self.weight_sum:.6f}｜"
            f"等权 {weight}｜{board}｜{self.verdict}"
        )


def _published_counts(conn: Connection, trade_date: date) -> dict[str, int]:
    """当日最近一次主链路 publish 记的「策略名 → 榜单条数」。"""
    for step in pipeline_steps(conn, trade_date):
        if step.get("name") != "publish":
            continue
        published = (step.get("detail") or {}).get("published") or {}
        return {str(key): int(value) for key, value in published.items()}
    return {}


def flagged_partitions(conn: Connection, *, trade_date: date | None = None) -> list[GhostPartition]:
    """列出「同一天被写过多次」的分区——只重放同一份榜不会新增 `created_at` 时刻。"""
    where = "WHERE s.trade_date = %s" if trade_date else ""
    params: tuple[Any, ...] = (trade_date,) if trade_date else ()
    sql = f"""
        SELECT s.strategy_id, c.name, s.trade_date,
               count(*) AS rows,
               count(DISTINCT s.created_at) AS publishes,
               sum(s.weight) AS weight_sum,
               min(s.weight) AS weight_min,
               max(s.weight) AS weight_max
        FROM strategy_signal s
        JOIN strategy_config c USING (strategy_id)
        {where}
        GROUP BY s.strategy_id, c.name, s.trade_date
        HAVING count(DISTINCT s.created_at) > 1
        ORDER BY s.trade_date DESC, count(*) DESC
    """
    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    out: list[GhostPartition] = []
    counts_cache: dict[date, dict[str, int]] = {}
    for row in rows:
        strategy_id, name, day = int(row[0]), str(row[1]), row[2]
        weight_min, weight_max = float(row[6]), float(row[7])
        uniform = weight_min if abs(weight_max - weight_min) < WEIGHT_TOLERANCE else None
        if day not in counts_cache:
            counts_cache[day] = _published_counts(conn, day)
        out.append(
            GhostPartition(
                strategy_id=strategy_id,
                name=name,
                trade_date=day,
                rows=int(row[3]),
                publishes=int(row[4]),
                weight_sum=float(row[5]),
                uniform_weight=uniform,
                board_rows=counts_cache[day].get(name),
            )
        )
    return out


def _republish(
    conn: Connection, trade_date: date, targets: dict[int, str]
) -> tuple[int, list[str]]:
    """按天重算这些配置的榜单并整集替换落库；单个配置失败不影响其余。"""
    backend = DefaultBackend(conn, get_settings().data_dir, PipelineSettings())
    symbols = [info.symbol for info in backend._trading_symbols(trade_date)]  # noqa: SLF001
    if not symbols:
        raise SystemExit(f"{trade_date} 当日无行情宇宙（日线没跑？），无法重算榜单")
    start = trade_date - timedelta(days=backend.settings.factor_lookback_days)
    meta = backend._build_meta(symbols, start, trade_date)  # noqa: SLF001
    stored = {item.strategy_id: item for item in list_strategies(conn)}

    deleted_total = 0
    failures: list[str] = []
    for strategy_id, name in sorted(targets.items()):
        item = stored.get(strategy_id)
        if item is None:
            failures.append(f"{name}#{strategy_id}：库里没有这个配置")
            continue
        try:
            panels = backend._load_panels(item.config, start, trade_date)  # noqa: SLF001
            strategy = ConfigurableStrategy(item.config, factor_panels=panels, meta=meta)
            signals = strategy.generate_signals(trade_date)
            write = save_signals(
                conn, strategy_id, trade_date, augment_reason_codes(conn, trade_date, list(signals))
            )
        except Exception as exc:  # noqa: BLE001 - 单配置失败要留在账上，不能静默跳过
            failures.append(f"{name}#{strategy_id}：{type(exc).__name__}: {exc}")
            continue
        deleted_total += write.deleted
        print(
            f"  {name}#{strategy_id}：榜 {write.inserted} 条｜清掉不在新榜的旧行 {write.deleted} 行"
        )
    conn.commit()
    return deleted_total, failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="只看某一天 YYYY-MM-DD")
    parser.add_argument("--apply", action="store_true", help="重算该日榜单并整集替换落库（写）")
    args = parser.parse_args()
    td = date.fromisoformat(args.date) if args.date else None

    if args.apply and td is None:
        raise SystemExit("--apply 需要 --date <某一天>：重算按天做，不接受全库一把清")

    with get_conn() as conn:
        found = flagged_partitions(conn, trade_date=td)
        if not found:
            scope = f"{td}" if td else "全库"
            print(f"{scope}：没有「同一天被写入多次」的榜单分区")
            return 0
        attention = [item for item in found if item.needs_attention]
        print(f"多次写入的分区 {len(found)} 个，其中需要处理 {len(attention)} 个：")
        for item in found:
            print(f"  {item.describe()}")

        if not args.apply:
            print("（未加 --apply：只读体检，不写库）")
            return 1 if attention else 0
        assert td is not None  # 上面已拦下 `--apply` 不带 `--date`

        targets = {item.strategy_id: item.name for item in found if item.trade_date == td}
        print(f"\n按 {td} 重算 {len(targets)} 个配置的榜单并整集替换：")
        deleted, failures = _republish(conn, td, targets)
        for message in failures:
            print(f"  失败 {message}")
        after = [item for item in flagged_partitions(conn, trade_date=td) if item.needs_attention]
        print(
            f"清账：删掉旧行 {deleted} 行｜重算失败 {len(failures)} 个"
            f"｜复检仍需处理 {len(after)} 个"
        )
        for item in after:
            print(f"  残留 {item.describe()}")
        return 1 if failures or after else 0


if __name__ == "__main__":
    sys.exit(main())
