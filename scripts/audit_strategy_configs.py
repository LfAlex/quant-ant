"""策略配置卫生体检（票 85）。

输出每个 strategy_config 行的关键卫生列现状与建议值：停牌/ST 过滤、市值下限、
成交时点、换手上限、单票权重上限。只读，可重复执行；默认落盘
`data/reports/ticket85/config_audit.json`。

用法：
  python -m scripts.audit_strategy_configs
  python -m scripts.audit_strategy_configs --json /tmp/audit.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from quant.core.db import get_conn

DEFAULT_JSON = Path("data/reports/ticket85/config_audit.json")


def _get(config: dict[str, Any], *path: str, default: Any = None) -> Any:
    node: Any = config
    for key in path:
        if not isinstance(node, dict):
            return default
        node = node.get(key)
    return default if node is None else node


def _set(config: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    node = config
    for key in path[:-1]:
        node = node.setdefault(key, {})
    node[path[-1]] = value


def suggestions(name: str, config: dict[str, Any]) -> dict[str, Any]:
    """按票 85 口径给出建议值；已合理的项不出现在返回值里。"""
    filters = config.get("filters") or {}
    selection = config.get("selection") or {}
    portfolio = config.get("portfolio") or {}
    backtest = config.get("backtest") or {}
    style = str(config.get("style") or "swing")
    rec: dict[str, Any] = {}

    if filters.get("suspend") is not False:
        rec["filters.suspend"] = False
    if filters.get("st") is not False:
        rec["filters.st"] = False
    if filters.get("mktcap") is None:
        # M3/缠论/Sequoia 用 30 亿下限；其余保留无下限但同样建议补，避免仙股。
        rec["filters.mktcap"] = [30, 3000]
    if backtest.get("deal") == "current_bar":
        rec["backtest.deal"] = "T1_open"
    cap = selection.get("turnover_cap")
    if cap is None:
        rec["selection.turnover_cap"] = 0.5 if style == "short_term" else 0.4
    max_weight = selection.get("max_weight")
    if max_weight is not None and float(max_weight) > 0.2:
        rec["selection.max_weight"] = 0.1
    if portfolio.get("max_weight") is None:
        rec["portfolio.max_weight"] = 0.1
    if portfolio.get("turnover_cap") is None:
        rec["portfolio.turnover_cap"] = rec.get("selection.turnover_cap", cap or 0.4)
    return rec


def apply_suggestions(config: dict[str, Any], rec: dict[str, Any]) -> dict[str, Any]:
    updated = json.loads(json.dumps(config))
    for dotted, value in rec.items():
        _set(updated, tuple(dotted.split(".")), value)
    return updated


def build_audit(conn: Any) -> dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, name, version, status, owner_id, config "
            "FROM strategy_config ORDER BY strategy_id"
        )
        rows = cur.fetchall()
    latest: dict[tuple[str, int | None], int] = {}
    for _strategy_id, name, version, _status, owner_id, _config in rows:
        key = (name, owner_id)
        if key not in latest or version > latest[key]:
            latest[key] = version

    items: list[dict[str, Any]] = []
    for strategy_id, name, version, status, owner_id, config in rows:
        payload = dict(config or {})
        rec = suggestions(name, payload)
        items.append(
            {
                "strategy_id": int(strategy_id),
                "name": name,
                "version": int(version),
                "status": status,
                "owner_id": owner_id,
                "is_latest": latest[(name, owner_id)] == version,
                "current": {
                    "suspend": _get(payload, "filters", "suspend"),
                    "st": _get(payload, "filters", "st"),
                    "mktcap": _get(payload, "filters", "mktcap"),
                    "deal": _get(payload, "backtest", "deal", default="T1_open"),
                    "turnover_cap": _get(payload, "selection", "turnover_cap"),
                    "max_weight": _get(payload, "selection", "max_weight"),
                    "portfolio_max_weight": _get(payload, "portfolio", "max_weight"),
                    "portfolio_turnover_cap": _get(payload, "portfolio", "turnover_cap"),
                },
                "suggestions": rec,
            }
        )
    return {
        "total": len(items),
        "with_suggestions": sum(1 for item in items if item["suggestions"]),
        "items": items,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    args = parser.parse_args()
    with get_conn() as conn:
        audit = build_audit(conn)
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "json": str(args.json),
                "total": audit["total"],
                "with_suggestions": audit["with_suggestions"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
