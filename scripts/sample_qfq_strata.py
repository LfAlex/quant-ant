"""分层抽样的口径：从**本轮新抓到事件**的标的里抽出对照样本（票 59 验收 7）。

样本必须能代表「全市场」而不是沪深300：票 58 那 32 只 qfq 对照全在成分股里，成分股的分红形状
（大额年度派息为主）与全市场（大量小额派息、送转、配股）不是一回事。这里把选择标准写进脚本，
是为了让「抽了哪些、为什么这样抽」可以被人复核，而不是留在一次终端滚动记录里。

三层形状的可得性不一样，脚本按实情报告，不假装抽到：

- **送转**：`corporate_event.share_ratio > 0`，库里直接可查。
- **配股**：两家供应商的分红接口都不返回配股（东财 `stock_fhps_detail_em` 的列里没有任何配股项，
  巨潮分红方案表同样只有派息/送股/转增），所以库里 `event_type='allotment'` 恒为 0 行。这一层
  **抽不出来**，报告里明确写成缺口——复权引擎支持 allotment，但没有任何数据源喂它。
- **期中分红**：`parse_akshare_events` 丢弃了东财的「报告期」列，落库后中期与年度分红长得一样，
  所以这一层必须回原始接口按报告期月份判定，探测到配额凑满为止。

用法（脚本会把下一步的完整命令打出来，也写进报告的 `next_command`）：

  .venv/bin/python -m scripts.sample_qfq_strata --batch ak_1 --batch ak_2 --batch ak_3
  .venv/bin/python -m scripts.validate_qfq --symbols $(.venv/bin/python -c "
      import json; print(' '.join(
          json.load(open('data/reports/qfq_strata_sample.json'))['symbols']))")

退出码：0=每个板块层都抽满配额且总数 ≥ --min-total；1=有层没抽满（数据太薄，得改口径而不是硬凑）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.ingestion.base import RateLimiter, call_with_backoff, fetch_budget

# (板块, 形状, 配额)。形状 send=含送转，cash=现金分红。北交所单列：它由 akshare 覆盖，
# 样本里没有它就等于把「BJ 入账」这件事留成没有外部对照的断言。
DEFAULT_CELLS: tuple[tuple[str, str, int], ...] = (
    ("主板", "send", 12),
    ("主板", "cash", 18),
    ("创业板", "send", 8),
    ("创业板", "cash", 10),
    ("科创板", "send", 7),
    ("科创板", "cash", 7),
    ("北交所", "send", 2),
    ("北交所", "cash", 3),
)
INTERIM_CELLS = ("主板", "创业板", "科创板")
DEFAULT_INTERIM_QUOTA = 8
DEFAULT_INTERIM_PROBE_MAX = 400


@dataclass(frozen=True)
class Candidate:
    """一只本轮抓到事件的标的及其形状标记。"""

    symbol: str
    board: str
    has_cash: bool
    has_send: bool
    has_allotment: bool

    @property
    def shapes(self) -> list[str]:
        out = []
        if self.has_send:
            out.append("send")
        if self.has_cash and not self.has_send:
            out.append("cash")
        if self.has_allotment:
            out.append("allotment")
        return out


def candidate_pool(conn: Connection, batches: list[str]) -> list[Candidate]:
    """本轮尝试台账 `ok` 且有生效事件行的标的。

    不用「今天 event 表里有行」定位：`corporate_event` 没有 created_at，票 58 那 362 只被重抓后
    同样「有行」，混进样本会把「新覆盖」读成「早就验过」。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH attempted AS (
                SELECT DISTINCT symbol FROM corporate_event_attempt
                WHERE batch = ANY(%s) AND status = 'ok'
            ),
            events AS (
                SELECT symbol,
                       bool_or(event_type = 'cash_div') AS has_cash,
                       bool_or(share_ratio > 0) AS has_send,
                       bool_or(event_type = 'allotment' OR COALESCE(alloc_ratio, 0) > 0)
                           AS has_allotment
                FROM corporate_event
                GROUP BY symbol
            )
            SELECT st.symbol, st.board, ev.has_cash, ev.has_send, ev.has_allotment
            FROM stock st
            JOIN attempted a ON a.symbol = st.symbol
            JOIN events ev ON ev.symbol = st.symbol
            ORDER BY st.symbol
            """,
            (batches,),
        )
        return [
            Candidate(
                symbol=str(row[0]),
                board=str(row[1]),
                has_cash=bool(row[2]),
                has_send=bool(row[3]),
                has_allotment=bool(row[4]),
            )
            for row in cur.fetchall()
        ]


def _spread(pool: list[Candidate], size: int) -> list[Candidate]:
    """等距取 size 只：覆盖整个代码段，且同一池子每次抽到同一批（可复现）。"""
    if size <= 0 or len(pool) <= size:
        return list(pool)
    step = len(pool) / size
    return [pool[int(index * step)] for index in range(size)]


def interim_report_periods(symbol: str, *, budget: int) -> list[str]:
    """该标的在东财分红表里的非年度报告期（`06-30`/`03-31`/`09-30` ⇒ 中期/季度分红）。

    只在抽样时用原始接口：落库的标准 frame 不带报告期，库里判不出这个形状。
    """
    import akshare as ak

    with fetch_budget(budget):
        frame = call_with_backoff(ak.stock_fhps_detail_em, symbol=symbol.split(".")[0])
    if frame is None or frame.empty or "报告期" not in frame.columns:
        return []
    if "除权除息日" in frame.columns:
        frame = frame[frame["除权除息日"].notna()]
    periods = []
    for value in frame["报告期"].dropna().astype(str):
        parsed = pd.to_datetime(value, errors="coerce")
        if pd.isna(parsed) or parsed.month == 12:
            continue
        periods.append(str(value)[:10])
    return periods


def pick_interim(
    pool: list[Candidate],
    *,
    taken: set[str],
    quota: int,
    probe_max: int,
    budget: int,
) -> tuple[list[Candidate], dict[str, Any]]:
    """按等距顺序探测报告期，凑满 quota 只中期/季度分红标的为止；报出探测口径。"""
    candidates = _spread(
        [
            item
            for item in pool
            if item.board in INTERIM_CELLS and item.has_cash and item.symbol not in taken
        ],
        probe_max,
    )
    limiter = RateLimiter(1.0)
    found: list[Candidate] = []
    probed: list[dict[str, Any]] = []
    for item in candidates:
        if len(found) >= quota:
            break
        limiter.wait()
        began = time.monotonic()
        try:
            periods = interim_report_periods(item.symbol, budget=budget)
        except Exception as exc:  # noqa: BLE001 - 单只探测失败不得毁掉整个样本
            logger.warning("{} 报告期探测失败：{}", item.symbol, exc)
            probed.append({"symbol": item.symbol, "error": f"{type(exc).__name__}: {exc}"})
            continue
        record = {
            "symbol": item.symbol,
            "non_annual_report_periods": periods[:5],
            "duration_ms": int((time.monotonic() - began) * 1000),
        }
        probed.append(record)
        if periods:
            found.append(item)
    return found, {
        "quota": quota,
        "probed": len(probed),
        "found": len(found),
        "criteria": "东财 stock_fhps_detail_em 的「报告期」月份 ≠ 12（中期/季度）且有除权除息日",
        "probe_max": probe_max,
        "evidence": probed[:8],
    }


def select_sample(
    pool: list[Candidate],
    *,
    cells: tuple[tuple[str, str, int], ...] = DEFAULT_CELLS,
    interim_quota: int = DEFAULT_INTERIM_QUOTA,
    probe_max: int = DEFAULT_INTERIM_PROBE_MAX,
    budget: int = 60,
) -> tuple[list[str], dict[str, Any]]:
    """先抽稀有形状（send），再抽纯派息，最后补中期分红；跨层去重，样本里一只只出现一次。"""
    taken: set[str] = set()
    cells_out: list[dict[str, Any]] = []
    allotment_rows = sum(1 for item in pool if item.has_allotment)
    for board, shape, quota in cells:
        cell_pool = [
            item
            for item in pool
            if item.board == board and shape in item.shapes and item.symbol not in taken
        ]
        picked = _spread(cell_pool, quota)
        for item in picked:
            taken.add(item.symbol)
        cells_out.append(
            {
                "board": board,
                "shape": shape,
                "quota": quota,
                "pool": len(cell_pool),
                "picked": len(picked),
                "short": max(0, quota - len(picked)),
                "symbols": [item.symbol for item in picked],
            }
        )
    interim, interim_info = pick_interim(
        pool, taken=taken, quota=interim_quota, probe_max=probe_max, budget=budget
    )
    for item in interim:
        taken.add(item.symbol)
    interim_info["symbols"] = [item.symbol for item in interim]
    short_cells = [cell for cell in cells_out if cell["short"]]
    return (
        sorted(taken),
        {
            "code_version": code_version(),
            "pool": len(pool),
            "pool_by_board": {
                board: sum(1 for item in pool if item.board == board)
                for board in sorted({item.board for item in pool})
            },
            "cells": cells_out,
            "short_cells": [f"{cell['board']}/{cell['shape']}" for cell in short_cells],
            "interim": interim_info,
            "allotment_stratum": {
                "available": allotment_rows > 0,
                "candidates_in_pool": allotment_rows,
                "reason": (
                    "本轮抓到事件的标的里没有任何配股行"
                    if allotment_rows == 0
                    else "有配股行，按 send 层抽"
                ),
                "evidence": (
                    "东财 stock_fhps_detail_em 返回列不含配股项；巨潮分红方案表只有派息/送股/转增"
                    "⇒ 复权引擎的 allotment 分支没有数据源喂入（票 59 实测）"
                    if allotment_rows == 0
                    else ""
                ),
            },
            "symbols": sorted(taken),
        },
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--batch",
        action="append",
        default=None,
        help="定位本轮抓取的尝试台账 batch（可重复）；默认取今天的全部 batch",
    )
    parser.add_argument("--interim-quota", type=int, default=DEFAULT_INTERIM_QUOTA)
    parser.add_argument("--interim-probe-max", type=int, default=DEFAULT_INTERIM_PROBE_MAX)
    parser.add_argument("--budget-seconds", type=int, default=60)
    parser.add_argument("--min-total", type=int, default=60)
    parser.add_argument(
        "--json",
        type=Path,
        default=Path("data/reports/qfq_strata_sample.json"),
        help="样本与口径输出路径",
    )
    args = parser.parse_args(argv)
    setup_logger()

    with get_conn() as conn:
        batches = args.batch
        if not batches:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT batch FROM corporate_event_attempt "
                    "WHERE attempted_at::date = %s AND batch <> 'smoke' ORDER BY batch",
                    (date.today(),),
                )
                batches = [str(row[0]) for row in cur.fetchall()]
        if not batches:
            logger.error("尝试台账里没有本轮 batch 的记录，先跑 scripts/ingest_events.py")
            return 1
        pool = candidate_pool(conn, batches)
    logger.info("样本池：batch {} → 本轮抓到事件的 {} 只标的", batches, len(pool))
    if not pool:
        return 1

    symbols, report = select_sample(
        pool,
        interim_quota=args.interim_quota,
        probe_max=args.interim_probe_max,
        budget=args.budget_seconds,
    )
    report["batches"] = batches
    report["min_total"] = args.min_total
    report["next_command"] = (
        ".venv/bin/python -m scripts.validate_qfq --symbols "
        + " ".join(symbols)
        + " --json data/reports/qfq_strata_validation.json"
    )
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    logger.info("样本已写入 {}（{} 只）", args.json, len(symbols))
    for cell in report["cells"]:
        logger.info(
            "  {} / {}：抽 {} 只（池 {} 只，配额 {}）",
            cell["board"],
            cell["shape"],
            cell["picked"],
            cell["pool"],
            cell["quota"],
        )
    logger.info(
        "  中期/季度分红：探测 {} 只命中 {} 只（配额 {}）",
        report["interim"]["probed"],
        report["interim"]["found"],
        args.interim_quota,
    )
    logger.info(
        "  配股层可得性：{}（{}）",
        "可抽" if report["allotment_stratum"]["available"] else "抽不出来",
        report["allotment_stratum"]["reason"],
    )

    problems = []
    if report["short_cells"]:
        problems.append(f"没抽满的层：{report['short_cells']}")
    if len(symbols) < args.min_total:
        problems.append(f"样本 {len(symbols)} 只 < 票面要求 {args.min_total} 只")
    if report["interim"]["found"] < args.interim_quota:
        problems.append("中期分红层没凑满（探测口径或数据太薄）")
    for line in problems:
        logger.error("样本不合格：{}", line)
    if problems:
        return 1
    logger.info("下一步：{}", report["next_command"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
