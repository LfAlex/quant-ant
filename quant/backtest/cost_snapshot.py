"""Immutable cost inputs for replaying a completed strategy run."""

import hashlib
import json
from dataclasses import replace
from decimal import InvalidOperation
from typing import Any

from quant.backtest.market_rules import RuleBook
from quant.backtest.strategy_runner import StrategyRunSettings

METHOD = "strategy-cost-v1"
FIELDS = (
    "fee",
    "stamp",
    "slippage",
    "participation_cap",
    "impact_coef",
    "max_impact",
    "dividend_tax_rate",
    "lot_size",
)


def freeze(settings: StrategyRunSettings, book: RuleBook) -> dict[str, Any]:
    terms = {name: getattr(settings, name) for name in FIELDS}
    content = {"method": METHOD, "terms": terms, "rule_set_hash": book.hash}
    digest = hashlib.sha256(
        json.dumps(content, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()
    return {**content, "version": digest, "rules": book.snapshot()}


def restore(settings: StrategyRunSettings, snapshot: dict) -> StrategyRunSettings:
    if not isinstance(snapshot, dict) or snapshot.get("method") != METHOD:
        raise ValueError("历史回测缺少可用的成本快照，不能按原成本重跑")
    try:
        book = RuleBook.from_snapshot(snapshot["rules"])
        restored = replace(
            settings, rule_book=book, **{key: snapshot["terms"][key] for key in FIELDS}
        )
        if freeze(restored, book) != snapshot:
            raise ValueError("成本版本不匹配")
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("历史成本快照校验失败") from exc
    return restored
