"""逐日状态宽表入库（多进程，baostock  tradestatus/isST 口径）。

用法：
  .venv/bin/python -m scripts.ingest_status --symbols 600519.SH 000001.SZ \\
      --range 2024-01-01 2024-01-31
  .venv/bin/python -m scripts.ingest_status --all --range 2023-01-01 2026-10-30 \\
      --workers 2 --resume

状态口径只有 baostock 提供（tradestatus/isST），故不走双源编排。
失败标的写入 logs/ingest_status.failures.json 并以非 0 退出——跳过不等于入库完成。

限流红线：baostock 按账号统计访问频率，实测 4 workers 状态入库 + 3 workers 日线
补采并行（≈7 个并发会话、每会话 0.1s 间隔）会触发 10001011「黑名单用户」，
此后连 login 都被拒。单作业 --workers 不超过 2，且不要与其他 baostock 作业并行。
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import sys
from datetime import date, timedelta
from pathlib import Path

from psycopg.connection import Connection

from quant.core.db import connect
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.base import SourceBanned
from quant.data.status import extract_status_from_daily, store_status

_worker_adapter: BaostockAdapter | None = None
_worker_conn: Connection | None = None


def _worker_init() -> None:
    """每进程独立 baostock 会话与 PG 连接。"""
    global _worker_adapter, _worker_conn
    _worker_adapter = BaostockAdapter(min_interval=0.5)
    _worker_conn = connect()


def _worker_fetch_symbol(args: tuple[str, date, date]) -> tuple[str, int, str]:
    symbol, start, end = args
    if _worker_adapter is None or _worker_conn is None:
        return symbol, 0, "error: worker not initialized"
    try:
        frame = _worker_adapter.fetch_daily(symbol, start, end)
        if frame is None or frame.empty:
            return symbol, 0, "empty"
        records = extract_status_from_daily(frame, symbol)
        if not records:
            return symbol, 0, "empty"
        written = store_status(_worker_conn, records)
        _worker_conn.commit()
        return symbol, written, "ok"
    except SourceBanned:
        # 封禁是全账号级别的：逐票记 error 只会把 5,912 只都写成同一条失败
        raise
    except Exception as exc:
        _worker_conn.rollback()
        return symbol, 0, f"error: {exc!r}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbols", nargs="+", help="指定 symbol 列表")
    group.add_argument("--all", action="store_true", help="全市场（从 stock 表读取）")
    parser.add_argument(
        "--range", nargs=2, metavar=("START", "END"), required=True, help="日期范围"
    )
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--resume",
        action="store_true",
        help="跳过 stock_status 中已有近端数据的标的（长作业被封禁中断后接着跑）",
    )
    parser.add_argument("--log-dir", type=Path, default=Path("logs"))
    args = parser.parse_args()

    setup_logger()
    start = date.fromisoformat(args.range[0])
    end = date.fromisoformat(args.range[1])
    if end < start:
        raise SystemExit("--range 终点早于起点")

    if args.all:
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT symbol FROM stock ORDER BY symbol")
            symbols = [str(row[0]) for row in cur.fetchall()]
            if args.resume:
                cur.execute(
                    "SELECT DISTINCT symbol FROM stock_status WHERE trade_date >= %s",
                    (end - timedelta(days=30),),
                )
                covered = {str(row[0]) for row in cur.fetchall()}
                before = len(symbols)
                symbols = [s for s in symbols if s not in covered]
                logger.info(
                    "--resume：已覆盖 {} 只，剩余 {} 只", before - len(symbols), len(symbols)
                )
    else:
        symbols = args.symbols
    if not symbols:
        if args.resume:
            logger.info("全部标的已在 stock_status 中覆盖，无需续跑")
            return 0
        raise SystemExit("标的清单为空，未入库任何状态")

    logger.info(
        "状态宽表入库：{} 只标的，{} workers，区间 {} ~ {}",
        len(symbols),
        args.workers,
        start,
        end,
    )

    tasks = [(symbol, start, end) for symbol in symbols]
    rows = 0
    ok = 0
    empty: list[str] = []
    errors: list[tuple[str, str]] = []
    banned: str | None = None
    with mp.Pool(processes=args.workers, initializer=_worker_init) as pool:
        results = pool.imap_unordered(_worker_fetch_symbol, tasks, chunksize=4)
        try:
            for i, (symbol, written, status) in enumerate(results, start=1):
                if status == "ok":
                    ok += 1
                    rows += written
                elif status == "empty":
                    empty.append(symbol)
                else:
                    errors.append((symbol, status))
                if i % 200 == 0:
                    logger.info("  进度 {}/{}（入库 {} 行）", i, len(tasks), rows)
        except SourceBanned as exc:
            banned = str(exc)

    if banned:
        logger.error(
            "baostock 会话被封禁，作业中止：{}——已入库标的可加 --resume 续跑，"
            "但须先降并发并等待封禁解除",
            banned,
        )
        return 1

    logger.info(
        "完成：成功 {} / 空数据 {} / 失败 {}，状态行 {} 条",
        ok,
        len(empty),
        len(errors),
        rows,
    )

    args.log_dir.mkdir(parents=True, exist_ok=True)
    if empty:
        out = args.log_dir / "ingest_status.empty.json"
        out.write_text(json.dumps(sorted(empty), ensure_ascii=False, indent=2), encoding="utf-8")
        logger.warning("空数据 {} 只，清单写入 {}", len(empty), out)
    if errors:
        out = args.log_dir / "ingest_status.failures.json"
        out.write_text(json.dumps(dict(errors), ensure_ascii=False, indent=2), encoding="utf-8")
        logger.error("失败 {} 只，清单写入 {}", len(errors), out)
        for symbol, status in errors[:10]:
            logger.error("  {}: {}", symbol, status)
        return 1
    if ok == 0:
        logger.error("全部标的位置数据为空——不判定为通过")
        return 1
    return 0


if __name__ == "__main__":
    mp.set_start_method("spawn", force=True)
    sys.exit(main())
