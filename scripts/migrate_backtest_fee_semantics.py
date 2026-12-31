"""把存量策略配置的 backtest.fee 从绝对费率迁移为佣金乘子（票 93）。

票 93 起 BacktestParams.fee 的含义是「相对制度参数时间表基准费率的乘子」（>=1.0），
基准佣金/印花税/过户费全部来自 market_rule_version。本脚本：

1. 读取 strategy_config 全部行；
2. fee < 1 的旧配置改写为 1.0（等价于原来的 0.0003 基准佣金）；
3. config_schema_version 置 2；
4. 用 StrategyConfig 重新校验并重算 config_hash，同步写回 lineage->>'config_hash'。

用法：
  .venv/bin/python -m scripts.migrate_backtest_fee_semantics --dry-run
  .venv/bin/python -m scripts.migrate_backtest_fee_semantics
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.strategy.config import StrategyConfig


def _migrate_config(raw: dict[str, Any]) -> tuple[dict[str, Any], str, bool]:
    config = dict(raw)
    backtest = dict(config.get("backtest") or {})
    fee = backtest.get("fee")
    changed = False
    if fee is not None and float(fee) < 1.0:
        backtest["fee"] = 1.0
        config["backtest"] = backtest
        changed = True

    parsed = StrategyConfig.from_dict(config)
    return config, parsed.config_hash, changed


def run(*, dry_run: bool) -> int:
    failures = 0
    migrated = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT strategy_id, name, version, config, lineage "
                "FROM strategy_config ORDER BY strategy_id"
            )
            rows = cur.fetchall()

        for strategy_id, name, version, raw_config, lineage in rows:
            try:
                config, config_hash, changed = _migrate_config(_as_dict(raw_config))
            except Exception as exc:  # noqa: BLE001 - 汇总报告，不中断其余行
                failures += 1
                logger.error(f"策略 {name} v{version}（id={strategy_id}）迁移失败：{exc}")
                continue

            lineage_hash = (lineage or {}).get("config_hash")
            if not changed and lineage_hash == config_hash:
                continue

            if not dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE strategy_config
                        SET config = %s,
                            config_schema_version = 2,
                            lineage = jsonb_set(
                                COALESCE(lineage, '{}'::jsonb),
                                '{config_hash}',
                                to_jsonb(%s::text),
                                true
                            )
                        WHERE strategy_id = %s
                        """,
                        (
                            json.dumps(config, ensure_ascii=False),
                            config_hash,
                            strategy_id,
                        ),
                    )
            migrated += 1
            logger.info(
                f"{'待迁移' if dry_run else '已迁移'}策略 {name} v{version}"
                f"（id={strategy_id}）{lineage_hash} -> {config_hash}"
            )

    logger.info(
        f"完成：待/已迁移 {migrated} 行，失败 {failures} 行"
        f"{'（dry-run，未写库）' if dry_run else ''}"
    )
    migrated_defs, failure_defs = _migrate_definitions(dry_run=dry_run)
    logger.info(
        f"任务定义：待/已迁移 {migrated_defs} 行，失败 {failure_defs} 行"
        f"{'（dry-run，未写库）' if dry_run else ''}"
    )
    return 1 if failures or failure_defs else 0


def _migrate_definitions(*, dry_run: bool) -> tuple[int, int]:
    migrated = 0
    failures = 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT definition_id, name, params FROM task_definition "
                "WHERE kind = 'strategy_backtest'"
            )
            rows = cur.fetchall()

        for definition_id, name, params in rows:
            data = _as_dict(params)
            legacy = data.get("fee")
            if legacy is None or float(legacy) >= 1.0:
                continue
            data["fee"] = 1.0
            if not dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE task_definition SET params = %s, updated_at = now() "
                        "WHERE definition_id = %s",
                        (json.dumps(data, ensure_ascii=False), definition_id),
                    )
            migrated += 1
            logger.info(
                f"{'待迁移' if dry_run else '已迁移'}任务定义 {name}"
                f"（id={definition_id}）fee {legacy} -> 1.0"
            )
    return migrated, failures


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return json.loads(value)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="只报告，不写库")
    args = parser.parse_args()
    setup_logger()
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
