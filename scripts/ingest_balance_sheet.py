"""资产负债表入库：资产总计 / 负债合计 → financial_report。

东财 `stock_zcfz_em` 按报告期一次返回全市场，逐季补齐 `financial_report` 里
长期为空的两列（票 51 实测 0 行非空 ⇒ `debt_ratio` 恒 NaN ⇒ 硬过滤 #15 清零）。
字段口径：`资产-总资产` = 资产总计，`负债-总负债` = 负债合计（不是流动负债）。

空返回是源故障而不是「这段时间没有数据」：记入失败清单并以非零退出，禁止补 0。

用法：
  .venv/bin/python -m scripts.ingest_balance_sheet --since-year 2016
  .venv/bin/python -m scripts.ingest_balance_sheet --periods 20260331 20251231
  .venv/bin/python -m scripts.ingest_balance_sheet --since-year 2024 --dry-run
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.data.financial import BalanceSheet, store_balance_sheet
from quant.data.ingestion.akshare_adapter import AkShareAdapter, parse_akshare_balance_sheet
from quant.data.ingestion.financial_parse import parse_report_period

PROGRESS_FILE = Path("data/balance_progress.json")
QUARTER_END = ("0331", "0630", "0930", "1231")


def report_dates(
    since_year: int,
    until_year: int,
    *,
    today: date | None = None,
) -> list[str]:
    """[since_year, until_year] 内已到期的报告期（季度末 YYYYMMDD，升序）。"""
    stamp = today or date.today()
    out: list[str] = []
    for year in range(since_year, until_year + 1):
        for suffix in QUARTER_END:
            if date.fromisoformat(f"{year}-{suffix[:2]}-{suffix[2:]}") <= stamp:
                out.append(f"{year}{suffix}")
    return out


def _load_progress() -> list[str]:
    if not PROGRESS_FILE.exists():
        return []
    try:
        payload = json.loads(PROGRESS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return [str(item) for item in payload] if isinstance(payload, list) else []


def _save_progress(done: list[str]) -> None:
    PROGRESS_FILE.parent.mkdir(parents=True, exist_ok=True)
    PROGRESS_FILE.write_text(json.dumps(sorted(set(done)), indent=2), encoding="utf-8")


def ingest_period(
    ak: AkShareAdapter,
    conn: Any,
    report_date: str,
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """抓取并写入单个报告期；空返回/无有效行一律抛错（不静默跳过）。"""
    frame = ak.fetch_balance_sheet(report_date)
    if frame is None or frame.empty:
        raise RuntimeError(f"stock_zcfz_em({report_date}) 返回空表")
    period = parse_report_period(report_date)
    if period is None:
        raise ValueError(f"报告期无法解析：{report_date!r}")
    rows: list[BalanceSheet] = parse_akshare_balance_sheet(frame, period)
    if not rows:
        raise RuntimeError(f"stock_zcfz_em({report_date}) 返回 {len(frame)} 行但无一有效")
    if dry_run:
        return {"fetched": len(frame), "valid": len(rows), "dropped": len(frame) - len(rows)}
    counts = store_balance_sheet(conn, rows)
    counts["fetched"] = len(frame)
    counts["dropped"] = len(frame) - len(rows)
    return counts


def coverage(conn: Any) -> tuple[int, int, int]:
    """(总行数, total_assets 非空, total_liab 非空)。"""
    with conn.cursor() as cur:
        cur.execute("SELECT count(*), count(total_assets), count(total_liab) FROM financial_report")
        row = cur.fetchone()
    return int(row[0]), int(row[1]), int(row[2])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since-year", type=int, default=2016)
    parser.add_argument("--until-year", type=int, default=date.today().year)
    parser.add_argument("--periods", nargs="*", help="显式报告期 YYYYMMDD 列表（优先于年份区间）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少个报告期（调试）")
    parser.add_argument("--resume", action="store_true", help="跳过进度文件里已完成的报告期")
    parser.add_argument("--dry-run", action="store_true", help="只抓取解析，不写库")
    args = parser.parse_args()
    setup_logger()

    periods = args.periods or report_dates(args.since_year, args.until_year)
    periods = [str(item) for item in periods]
    if args.limit:
        periods = periods[: args.limit]

    done = set(_load_progress()) if args.resume else set()
    todo = [item for item in periods if item not in done]
    logger.info(
        "资产负债表入库：{} 个报告期（跳过已完成 {} 个），写库={}",
        len(todo),
        len(periods) - len(todo),
        not args.dry_run,
    )

    ak = AkShareAdapter()
    completed = set(done)
    failed: list[str] = []
    totals = {"updated": 0, "inserted": 0, "skipped": 0, "fetched": 0, "dropped": 0}
    for index, report_date in enumerate(todo, start=1):
        try:
            if args.dry_run:
                counts = ingest_period(ak, None, report_date, dry_run=True)
            else:
                with get_conn() as conn:
                    counts = ingest_period(ak, conn, report_date)
                    conn.commit()
            for key, value in counts.items():
                totals[key] = totals.get(key, 0) + int(value)
            completed.add(report_date)
            if not args.dry_run:
                _save_progress(sorted(completed))
            logger.info(
                "[{}/{}] {} 源 {} 行 → 更新 {} / 新建 {} / 跳过 {}（无效 {}）",
                index,
                len(todo),
                report_date,
                counts.get("fetched", 0),
                counts.get("updated", 0),
                counts.get("inserted", 0),
                counts.get("skipped", 0),
                counts.get("dropped", 0),
            )
        except Exception as exc:  # noqa: BLE001 - 单期失败继续，但必须非零退出
            failed.append(report_date)
            logger.error("[{}/{}] {} 失败：{}", index, len(todo), report_date, exc)

    if not args.dry_run:
        with get_conn() as conn:
            total, assets, liab = coverage(conn)
        logger.info(
            "financial_report 覆盖：{} 行，total_assets 非空 {}，total_liab 非空 {}",
            total,
            assets,
            liab,
        )
    logger.info(
        "完成：更新 {} / 新建 {} / 标的不在库 {} / 无效行 {}，失败 {} 个报告期",
        totals["updated"],
        totals["inserted"],
        totals["skipped"],
        totals["dropped"],
        len(failed),
    )
    if failed:
        logger.error("失败报告期：{}", ", ".join(failed))
        return 1
    if not todo:
        logger.error("没有任何报告期被处理（都在进度文件里？去掉 --resume 重试）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
