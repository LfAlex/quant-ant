"""股票代码/名称/别名搜索（票 63 工作台补全）。

索引在进程内构建：`stock` 表（symbol/name/board）+ 可选的 `data/symbol_alias.csv`
（`symbol,alias` 两列，可多行同 symbol）。不引入拼音依赖——需要拼音时先写别名文件。

匹配优先级（`matched_by`）：代码精确 > 代码前缀 > 名称前缀 > 别名精确 > 别名前缀 >
代码包含 > 名称包含。同分按 symbol 升序，保证同一查询两次结果一致。
"""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

MATCH_ORDER = (
    "code_exact",
    "code_prefix",
    "name_prefix",
    "alias_exact",
    "alias_prefix",
    "code_contains",
    "name_contains",
)
_RANK = {reason: index for index, reason in enumerate(MATCH_ORDER)}


@dataclass(frozen=True)
class SymbolRow:
    symbol: str
    name: str
    board: str | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class SymbolHit:
    symbol: str
    name: str
    board: str | None
    matched_by: str

    def to_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "name": self.name,
            "board": self.board,
            "matched_by": self.matched_by,
        }


def _bare(symbol: str) -> str:
    return symbol.split(".", 1)[0].lower()


class SymbolIndex:
    """不可变索引；刷新由调用方（仓储）按 TTL 重建。"""

    def __init__(self, rows: Iterable[SymbolRow]) -> None:
        self.rows = tuple(rows)

    @classmethod
    def from_sources(
        cls,
        stock: Sequence[Mapping[str, object]],
        aliases: Mapping[str, Sequence[str]] | None = None,
    ) -> SymbolIndex:
        alias_map = {key.upper(): tuple(values) for key, values in (aliases or {}).items()}
        rows = []
        for item in stock:
            symbol = str(item["symbol"]).upper()
            rows.append(
                SymbolRow(
                    symbol=symbol,
                    name=str(item.get("name") or ""),
                    board=str(item["board"]) if item.get("board") else None,
                    aliases=alias_map.get(symbol, ()),
                )
            )
        return cls(rows)

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        board: str | None = None,
    ) -> list[SymbolHit]:
        text = query.strip().lower()
        if not text:
            return []
        wanted_board = board.strip().upper() if board else None
        found: dict[str, tuple[str, SymbolHit]] = {}
        for row in self.rows:
            if wanted_board and (row.board or "").upper() != wanted_board:
                continue
            reason = _match(row, text)
            if reason is None:
                continue
            existing = found.get(row.symbol)
            if existing is None or _RANK[reason] < _RANK[existing[0]]:
                found[row.symbol] = (
                    reason,
                    SymbolHit(row.symbol, row.name, row.board, reason),
                )
        ordered = sorted(found.values(), key=lambda pair: (_RANK[pair[0]], pair[1].symbol))
        return [hit for _, hit in ordered[: max(1, int(limit))]]


def _match(row: SymbolRow, text: str) -> str | None:
    symbol = row.symbol.lower()
    code = _bare(symbol)
    name = row.name.lower()
    if symbol == text or code == text:
        return "code_exact"
    if code.startswith(text):
        return "code_prefix"
    if name and name.startswith(text):
        return "name_prefix"
    for alias in row.aliases:
        lowered = alias.lower()
        if lowered == text:
            return "alias_exact"
        if lowered.startswith(text):
            return "alias_prefix"
    if text in code:
        return "code_contains"
    if text in name:
        return "name_contains"
    return None


def load_alias_file(path: Path | str) -> dict[str, tuple[str, ...]]:
    """读 `symbol,alias`；文件不存在返回空（别名是可选增强，不是硬依赖）。

    同 symbol 多行会合并；空行、缺列与首行表头都跳过。
    """
    target = Path(path)
    if not target.exists():
        return {}
    merged: dict[str, list[str]] = {}
    with target.open("r", encoding="utf-8", newline="") as handle:
        for index, row in enumerate(csv.reader(handle)):
            if len(row) < 2:
                continue
            symbol, alias = row[0].strip().upper(), row[1].strip()
            if not symbol or not alias:
                continue
            if index == 0 and symbol == "SYMBOL" and alias.lower() == "alias":
                continue
            bucket = merged.setdefault(symbol, [])
            if alias not in bucket:
                bucket.append(alias)
    return {symbol: tuple(values) for symbol, values in merged.items()}


__all__ = [
    "MATCH_ORDER",
    "SymbolHit",
    "SymbolIndex",
    "SymbolRow",
    "load_alias_file",
]
