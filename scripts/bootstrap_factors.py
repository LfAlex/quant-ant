"""因子注册 bootstrap：扫描 quant.factor.factors 并写入 factor_registry。

装饰器只打标不写库；本脚本显式注册，可重复执行（幂等，不升版本）。

用法：
  .venv/bin/python -m scripts.bootstrap_factors
  .venv/bin/python -m scripts.bootstrap_factors --dry-run --json
"""

from __future__ import annotations

import argparse
import json
import sys

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.factor.bootstrap import (
    bootstrap_factors,
    discover_factor_specs,
    plan_bootstrap,
)
from quant.factor.registry import list_factors


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="因子注册 bootstrap")
    parser.add_argument("--dry-run", action="store_true", help="只对比不写库")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    setup_logger()
    args = _parse_args(argv)
    specs = discover_factor_specs()

    if args.dry_run:
        with get_conn() as conn:
            to_register, to_update, skipped = plan_bootstrap(list_factors(conn), specs)
        payload = {
            "dry_run": True,
            "discovered": len(specs),
            "registered": [spec.name for spec in to_register],
            "updated": [spec.name for spec in to_update],
            "skipped": skipped,
        }
    else:
        with get_conn() as conn:
            report = bootstrap_factors(conn, specs)
        payload = report.to_dict()
        payload["dry_run"] = False

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"因子 bootstrap：发现 {payload['discovered']} 个因子")
        print(
            f"  新增 {len(payload['registered'])} / "
            f"更新 {len(payload['updated'])} / "
            f"跳过 {len(payload['skipped'])}"
        )
        for name in payload["registered"]:
            print(f"  + {name}")
        for item in payload["updated"]:
            name = item["name"] if isinstance(item, dict) else item
            version = item.get("factor_id") if isinstance(item, dict) else None
            suffix = f"（factor_id={version}）" if version is not None else ""
            print(f"  ~ {name}{suffix}")
        if not payload["registered"] and not payload["updated"]:
            logger.info("注册表已是最新，无需变更")
    return 0 if specs else 1


if __name__ == "__main__":
    sys.exit(main())
