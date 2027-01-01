"""制度参数时间表：按 (board, date) 解析涨跌幅、费率与交易约束。

`market_rule_version` 是唯一来源；`default_rule_book()` 仅用于离线测试与
没有数据库连接的脚本，生产回测必须传入从库里加载的 RuleBook。
"""

from __future__ import annotations

import hashlib
import json
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from psycopg.connection import Connection

from quant.matcher import MarketRule


class RuleSetMissing(ValueError):
    """制度参数时间表缺少可用的版本。"""

    code = "RULE_SET_MISSING"


@dataclass(frozen=True)
class ResolvedRule:
    board: str
    effective_from: date
    effective_to: date | None
    price_limit_pct: Decimal
    commission_rate: Decimal
    min_commission: Decimal
    stamp_tax_rate: Decimal
    transfer_fee_rate: Decimal
    lot_size: int
    t_plus: int
    participation_cap: Decimal
    impact_coef: Decimal
    max_impact: Decimal
    first_day_no_limit: bool

    def to_market_rule(self, *, market: str, fee_multiplier: float = 1.0) -> MarketRule:
        multiplier = Decimal(str(fee_multiplier))
        return MarketRule(
            market=market,
            limit_ratio=self.price_limit_pct,
            commission_rate=self.commission_rate * multiplier,
            min_commission=self.min_commission,
            stamp_tax_rate=self.stamp_tax_rate,
            transfer_fee_rate=self.transfer_fee_rate,
            first_day_no_limit=self.first_day_no_limit,
        )


def classify_board(symbol: str, *, is_st: bool = False) -> str:
    """把股票代码映射到制度板块；ST 需调用方显式提供。"""
    code, _, suffix = symbol.partition(".")
    if is_st:
        return "st"
    if suffix == "BJ":
        return "bse"
    if code.startswith(("300", "301")):
        return "gem"
    if code.startswith(("688", "689")):
        return "star"
    if suffix == "SH":
        return "sh_main"
    if suffix == "SZ":
        return "sz_main"
    raise ValueError(f"无法识别板块：{symbol!r}")


def market_of(symbol: str) -> str:
    return symbol.rpartition(".")[2] if "." in symbol else ""


class RuleBook:
    """一组按板块排序的规则版本，解析为最近生效版本。"""

    def __init__(self, rules: Iterable[ResolvedRule]) -> None:
        rules = sorted(rules, key=_sort_key)
        grouped: dict[str, list[ResolvedRule]] = defaultdict(list)
        for rule in rules:
            grouped[rule.board].append(rule)
        self._by_board = dict(grouped)
        self._dates = {
            board: [rule.effective_from for rule in items]
            for board, items in self._by_board.items()
        }
        payload = self.snapshot()
        self.hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def snapshot(self) -> list[dict[str, Any]]:
        return [_canonical_rule(rule) for rules in self._by_board.values() for rule in rules]

    @classmethod
    def from_snapshot(cls, rows: list[dict[str, Any]]) -> RuleBook:
        if not rows:
            raise ValueError("历史制度参数为空")
        rules = []
        for row in rows:
            data = dict(row)
            for key in ("effective_from", "effective_to"):
                if data[key] is not None:
                    data[key] = date.fromisoformat(data[key])
            rules.append(_from_row(data))
        return cls(rules)

    @property
    def boards(self) -> tuple[str, ...]:
        return tuple(sorted(self._by_board))

    def resolve(self, board: str, trade_date: date) -> ResolvedRule:
        rules = self._by_board.get(board)
        if not rules:
            raise RuleSetMissing(f"RULE_SET_MISSING: 板块 {board} 无制度参数版本")
        index = bisect_right(self._dates[board], trade_date) - 1
        if index < 0:
            raise RuleSetMissing(f"RULE_SET_MISSING: 板块 {board} 在 {trade_date} 之前无生效版本")
        rule = rules[index]
        if rule.effective_to is not None and rule.effective_to < trade_date:
            raise RuleSetMissing(f"RULE_SET_MISSING: 板块 {board} 在 {trade_date} 无生效版本")
        return rule

    def resolve_symbol(self, symbol: str, trade_date: date, *, is_st: bool = False) -> ResolvedRule:
        return self.resolve(classify_board(symbol, is_st=is_st), trade_date)


def _canonical_rule(rule: ResolvedRule) -> dict[str, Any]:
    return {
        "board": rule.board,
        "effective_from": rule.effective_from.isoformat(),
        "effective_to": rule.effective_to.isoformat() if rule.effective_to else None,
        "price_limit_pct": str(rule.price_limit_pct),
        "commission_rate": str(rule.commission_rate),
        "min_commission": str(rule.min_commission),
        "stamp_tax_rate": str(rule.stamp_tax_rate),
        "transfer_fee_rate": str(rule.transfer_fee_rate),
        "lot_size": rule.lot_size,
        "t_plus": rule.t_plus,
        "participation_cap": str(rule.participation_cap),
        "impact_coef": str(rule.impact_coef),
        "max_impact": str(rule.max_impact),
        "first_day_no_limit": rule.first_day_no_limit,
    }


def _sort_key(rule: ResolvedRule) -> tuple[str, date]:
    return (rule.board, rule.effective_from)


_RULE_COLUMNS = (
    "board",
    "effective_from",
    "effective_to",
    "price_limit_pct",
    "commission_rate",
    "min_commission",
    "stamp_tax_rate",
    "transfer_fee_rate",
    "lot_size",
    "t_plus",
    "participation_cap",
    "impact_coef",
    "max_impact",
    "first_day_no_limit",
)


def _from_row(row: Mapping[str, Any]) -> ResolvedRule:
    def dec(name: str) -> Decimal:
        return row[name] if isinstance(row[name], Decimal) else Decimal(str(row[name]))

    return ResolvedRule(
        board=str(row["board"]),
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        price_limit_pct=dec("price_limit_pct"),
        commission_rate=dec("commission_rate"),
        min_commission=dec("min_commission"),
        stamp_tax_rate=dec("stamp_tax_rate"),
        transfer_fee_rate=dec("transfer_fee_rate"),
        lot_size=int(row["lot_size"]),
        t_plus=int(row["t_plus"]),
        participation_cap=dec("participation_cap"),
        impact_coef=dec("impact_coef"),
        max_impact=dec("max_impact"),
        first_day_no_limit=bool(row["first_day_no_limit"]),
    )


def load_rule_book(
    conn: Connection,
    *,
    require: bool = True,
) -> RuleBook:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT " + ", ".join(_RULE_COLUMNS) + " FROM market_rule_version "
            "ORDER BY board, effective_from",
            (),
        )
        rows = cur.fetchall()
    rules = [_from_row(dict(zip(_RULE_COLUMNS, row, strict=True))) for row in rows]
    if require and not rules:
        raise RuleSetMissing("RULE_SET_MISSING: market_rule_version 没有可用版本")
    return RuleBook(rules)


def resolve_rule(conn: Connection, *, board: str, trade_date: date) -> ResolvedRule:
    """查生效版本；缺失时抛 RuleSetMissing，绝不回退到常数。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT " + ", ".join(_RULE_COLUMNS) + " FROM market_rule_version "
            "WHERE board = %s AND effective_from <= %s "
            "AND (effective_to IS NULL OR effective_to >= %s) "
            "ORDER BY effective_from DESC LIMIT 1",
            (board, trade_date, trade_date),
        )
        row = cur.fetchone()
    if row is None:
        raise RuleSetMissing(f"RULE_SET_MISSING: 板块 {board} 在 {trade_date} 无生效版本")
    return _from_row(dict(zip(_RULE_COLUMNS, row, strict=True)))


def _seed_row(
    board: str,
    since: str,
    *,
    limit: str,
    stamp: str,
    transfer: str,
) -> dict[str, Any]:
    return {
        "board": board,
        "effective_from": date.fromisoformat(since),
        "effective_to": None,
        "price_limit_pct": Decimal(limit),
        "commission_rate": Decimal("0.0003"),
        "min_commission": Decimal("5"),
        "stamp_tax_rate": Decimal(stamp),
        "transfer_fee_rate": Decimal(transfer),
        "lot_size": 100,
        "t_plus": 1,
        "participation_cap": Decimal("0.1"),
        "impact_coef": Decimal("0.05"),
        "max_impact": Decimal("0.02"),
        "first_day_no_limit": True,
    }


DEFAULT_RULE_SEED: tuple[ResolvedRule, ...] = tuple(
    _from_row(row)
    for row in (
        _seed_row("sh_main", "2005-01-01", limit="0.10", stamp="0.003", transfer="0.00002"),
        _seed_row("sh_main", "2008-09-19", limit="0.10", stamp="0.001", transfer="0.00002"),
        _seed_row("sh_main", "2022-04-29", limit="0.10", stamp="0.001", transfer="0.00001"),
        _seed_row("sh_main", "2023-08-28", limit="0.10", stamp="0.0005", transfer="0.00001"),
        _seed_row("sz_main", "2005-01-01", limit="0.10", stamp="0.003", transfer="0"),
        _seed_row("sz_main", "2008-09-19", limit="0.10", stamp="0.001", transfer="0"),
        _seed_row("sz_main", "2022-04-29", limit="0.10", stamp="0.001", transfer="0.00001"),
        _seed_row("sz_main", "2023-08-28", limit="0.10", stamp="0.0005", transfer="0.00001"),
        _seed_row("gem", "2009-10-30", limit="0.10", stamp="0.001", transfer="0"),
        _seed_row("gem", "2020-08-24", limit="0.20", stamp="0.001", transfer="0"),
        _seed_row("gem", "2022-04-29", limit="0.20", stamp="0.001", transfer="0.00001"),
        _seed_row("gem", "2023-08-28", limit="0.20", stamp="0.0005", transfer="0.00001"),
        _seed_row("star", "2019-07-22", limit="0.20", stamp="0.001", transfer="0.00002"),
        _seed_row("star", "2022-04-29", limit="0.20", stamp="0.001", transfer="0.00001"),
        _seed_row("star", "2023-08-28", limit="0.20", stamp="0.0005", transfer="0.00001"),
        _seed_row("bse", "2021-11-15", limit="0.30", stamp="0.001", transfer="0"),
        _seed_row("bse", "2023-08-28", limit="0.30", stamp="0.0005", transfer="0"),
        _seed_row("st", "2005-01-01", limit="0.05", stamp="0.003", transfer="0.00002"),
        _seed_row("st", "2008-09-19", limit="0.05", stamp="0.001", transfer="0.00002"),
        _seed_row("st", "2022-04-29", limit="0.05", stamp="0.001", transfer="0.00001"),
        _seed_row("st", "2023-08-28", limit="0.05", stamp="0.0005", transfer="0.00001"),
    )
)


def default_rule_book() -> RuleBook:
    return RuleBook(DEFAULT_RULE_SEED)
