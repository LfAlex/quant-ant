"""原始日线入库：全量或增量拉取 → Parquet 年分区（只存不复权价）。

双源编排：AkShare 主源优先，失败自动切换 baostock 补源。

用法：
  .venv/bin/python -m scripts.ingest_daily --symbols 600519.SH 000001.SZ
  .venv/bin/python -m scripts.ingest_daily --symbols 600519.SH --start 2007-01-01  # 强制全量
增量模式（默认）：从库内该股最后日期回退 7 个日历日重拉，覆盖修订。
失败清单：logs/ingest_daily.failures.json
切换日志：logs/source_switches.jsonl
"""

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from quant.core.config import get_settings
from quant.core.logger import logger, setup_logger
from quant.data.ingestion.daily_sync import sync_symbol
from quant.data.ingestion.orchestrator import SourceOrchestrator


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbols", nargs="+", required=True, help="统一格式 symbol 列表")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()

    setup_logger()
    settings = get_settings()
    orchestrator = SourceOrchestrator()
    failures: dict[str, str] = {}
    try:
        for symbol in args.symbols:
            try:
                n = sync_symbol(orchestrator, settings.data_dir, symbol, args.start, args.end)
                if n == 0:
                    logger.info("{} 无新数据（已最新）", symbol)
            except Exception as exc:
                failures[symbol] = repr(exc)
                logger.error("{} 拉取失败：{}", symbol, exc)
    finally:
        orchestrator.close()

    if failures:
        path = Path("logs")
        path.mkdir(exist_ok=True)
        out = path / "ingest_daily.failures.json"
        out.write_text(json.dumps(failures, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.error("失败清单写入 {}（{} 只）", out, len(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
