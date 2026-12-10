"""把出厂配置的退出规则同步到库内策略。

原位更新而不新开版本，是为了避免 strategy_signal / paper_portfolio 绑定旧 id
后断档；退出规则只影响成交，不影响选股信号。同步时只替换 exit_rules，并把
lineage.config_hash 一起刷新，避免配置与血缘哈希不一致。

用法：
  python -m scripts.apply_factory_exit_rules --dry-run
  python -m scripts.apply_factory_exit_rules --status active --status draft
  python -m scripts.apply_factory_exit_rules --name 缠论三买 --dry-run
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from quant.core.db import get_conn
from quant.strategy.config import ExitRules, StrategyConfig
from quant.strategy.factory import FACTORY_CONFIGS


def _normalized_rules(payload: Any) -> ExitRules | None:
    if not isinstance(payload, dict):
        return None
    try:
        return ExitRules.model_validate(payload)
    except ValueError:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", action="append", help="只同步指定策略名，可重复")
    parser.add_argument(
        "--status",
        action="append",
        help="同步这些状态（默认 active），可重复",
    )
    parser.add_argument("--dry-run", action="store_true", help="只输出 diff，不落库")
    args = parser.parse_args()

    statuses = args.status or ["active"]
    names = set(args.name or [])
    changed: list[dict[str, object]] = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, name, status, version, config, lineage FROM strategy_config "
            "WHERE status = ANY(%s) ORDER BY strategy_id",
            (statuses,),
        )
        rows = cur.fetchall()
        for strategy_id, name, status, version, config, lineage in rows:
            if names and name not in names:
                continue
            factory = FACTORY_CONFIGS.get(name)
            rules = factory.get("exit_rules") if factory else None
            if rules is None:
                continue
            payload = dict(config or {})
            before = payload.get("exit_rules")
            old_rules = _normalized_rules(before)
            new_rules = ExitRules.model_validate(rules)
            if old_rules == new_rules:
                continue
            payload["exit_rules"] = new_rules.model_dump(mode="json")
            config_model = StrategyConfig.from_dict(payload)
            # 只替换 exit_rules，其余字段保持库内原样，避免无关 diff。
            normalized = dict(payload)
            changed.append(
                {
                    "strategy_id": strategy_id,
                    "name": name,
                    "status": status,
                    "version": version,
                    "before": before,
                    "after": normalized["exit_rules"],
                    "config_hash_before": (lineage or {}).get("config_hash"),
                    "config_hash_after": config_model.config_hash,
                }
            )
            if args.dry_run:
                continue
            cur.execute(
                "UPDATE strategy_config SET config = %s::jsonb, "
                "lineage = jsonb_set(COALESCE(lineage, '{}'::jsonb), "
                "'{config_hash}', to_jsonb(%s::text), true) "
                "WHERE strategy_id = %s",
                (
                    json.dumps(normalized, ensure_ascii=False, default=str),
                    config_model.config_hash,
                    strategy_id,
                ),
            )

    print(
        json.dumps(
            {"dry_run": args.dry_run, "statuses": statuses, "changed": changed},
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
