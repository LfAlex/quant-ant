"""按票 85 的卫生建议批量修正策略配置（默认只改每个策略名的最新版本）。

修正记录 before/after 落盘 `data/reports/ticket85/config_fix.json`；`--dry-run`
只输出 diff。退役历史版本默认不动，避免把旧回测口径改写掉。

用法：
  python -m scripts.fix_strategy_config_hygiene --dry-run
  python -m scripts.fix_strategy_config_hygiene
  python -m scripts.fix_strategy_config_hygiene --all-versions
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from quant.core.db import get_conn
from quant.strategy.config import StrategyConfig
from scripts.audit_strategy_configs import apply_suggestions, suggestions

DEFAULT_JSON = Path("data/reports/ticket85/config_fix.json")
DRY_RUN_JSON = Path("data/reports/ticket85/config_fix_dry_run.json")


def _read(config: dict[str, Any], dotted: str) -> Any:
    node: Any = config
    for key in dotted.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--all-versions", action="store_true")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()
    out_path = args.json or (DRY_RUN_JSON if args.dry_run else DEFAULT_JSON)

    changed: list[dict[str, Any]] = []
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, name, version, status, owner_id, config "
            "FROM strategy_config ORDER BY strategy_id"
        )
        rows = cur.fetchall()
        latest: dict[tuple[str, int | None], int] = {}
        for _strategy_id, name, version, _status, owner_id, _config in rows:
            key = (name, owner_id)
            latest[key] = max(latest.get(key, 0), int(version))
        for strategy_id, name, version, status, owner_id, config in rows:
            if not args.all_versions and int(version) != latest[(name, owner_id)]:
                continue
            payload = dict(config or {})
            rec = suggestions(name, payload)
            if not rec:
                continue
            updated = apply_suggestions(payload, rec)
            StrategyConfig.from_dict(updated)
            changed.append(
                {
                    "strategy_id": int(strategy_id),
                    "name": name,
                    "version": int(version),
                    "status": status,
                    "before": {key: _read(payload, key) for key in rec},
                    "after": rec,
                }
            )
            if args.dry_run:
                continue
            cur.execute(
                "UPDATE strategy_config SET config = %s::jsonb WHERE strategy_id = %s",
                (json.dumps(updated, ensure_ascii=False), strategy_id),
            )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"dry_run": args.dry_run, "changed": changed}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps({"dry_run": args.dry_run, "changed": len(changed), "json": str(out_path)}))


if __name__ == "__main__":
    main()
