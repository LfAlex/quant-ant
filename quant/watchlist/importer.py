"""自选股批量导入解析（票 66）。

不猜测：只有代码精确、带后缀代码、名称/别名精确才落 `resolved`；
同名多票进 `ambiguous`，其余进 `unknown`，由调用方原样展示。

输入切分规则：
- 换行、逗号、分号、制表符与空白都视为分隔符，支持"一行一只/一行多只/CSV 导出"混用；
- CSV 的额外列（名称、行业、备注）也会逐个解析：能解析的并入结果，解析不了的进 `unknown`，
  不静默丢弃；
- `#` 开头为注释；`代码/名称/symbol/name` 等表头词跳过。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.data.symbol_search import load_alias_file

HEADER_TOKENS = frozenset(
    {
        "代码",
        "名称",
        "股票代码",
        "股票名称",
        "证券代码",
        "证券名称",
        "symbol",
        "code",
        "name",
        "ts_code",
    }
)
_CSV_SEP = re.compile(r"[,;，；、|｜\t]")
_SPACE_SEP = re.compile(r"\s+")
_SUFFIX = re.compile(r"^(?P<code>\d{6})\.(?P<exchange>SH|SZ|BJ)$", re.IGNORECASE)
_PREFIX = re.compile(r"^(?P<exchange>SH|SZ|BJ)(?P<code>\d{6})$", re.IGNORECASE)
_BARE_CODE = re.compile(r"^\d{6}$")


@dataclass(frozen=True)
class SymbolTable:
    names: dict[str, str] = field(default_factory=dict)
    by_code: dict[str, tuple[str, ...]] = field(default_factory=dict)
    by_name: dict[str, tuple[str, ...]] = field(default_factory=dict)
    by_alias: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class ImportResolution:
    symbols: tuple[str, ...]
    matched: dict[str, str]
    unknown: tuple[str, ...]
    ambiguous: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbols": list(self.symbols),
            "unknown": list(self.unknown),
            "ambiguous": list(self.ambiguous),
        }


def load_symbol_table(conn: Connection, alias_path: Path | str | None = None) -> SymbolTable:
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM stock ORDER BY symbol")
        rows = cur.fetchall()
    names = {str(symbol): str(name or "") for symbol, name in rows}
    by_code: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for symbol, name in names.items():
        by_code.setdefault(symbol.split(".", 1)[0], []).append(symbol)
        key = name.strip().lower()
        if key:
            by_name.setdefault(key, []).append(symbol)
    by_alias: dict[str, list[str]] = {}
    aliases = load_alias_file(alias_path) if alias_path else {}
    for symbol, values in aliases.items():
        if symbol not in names:
            continue
        for alias in values:
            key = alias.strip().lower()
            if key:
                by_alias.setdefault(key, []).append(symbol)
    return SymbolTable(
        names=names,
        by_code={key: tuple(sorted(set(value))) for key, value in by_code.items()},
        by_name={key: tuple(sorted(set(value))) for key, value in by_name.items()},
        by_alias={key: tuple(sorted(set(value))) for key, value in by_alias.items()},
    )


def tokenize_import(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        for part in _CSV_SEP.split(line):
            for candidate in _SPACE_SEP.split(part.strip()):
                token = _clean(candidate)
                if not token or token.lower() in HEADER_TOKENS:
                    continue
                tokens.append(token)
    return tokens


def resolve_import(text: str, table: SymbolTable) -> ImportResolution:
    matched: dict[str, str] = {}
    symbols: list[str] = []
    unknown: list[str] = []
    ambiguous: list[dict[str, Any]] = []
    seen_unknown: set[str] = set()
    for token in tokenize_import(text):
        symbol, candidates = _resolve_token(token, table)
        if symbol is not None:
            matched[token] = symbol
            if symbol not in symbols:
                symbols.append(symbol)
        elif candidates:
            if token not in {item["token"] for item in ambiguous}:
                ambiguous.append({"token": token, "candidates": list(candidates)})
        elif token not in seen_unknown:
            seen_unknown.add(token)
            unknown.append(token)
    return ImportResolution(
        symbols=tuple(symbols),
        matched=matched,
        unknown=tuple(unknown),
        ambiguous=tuple(ambiguous),
    )


def resolve_symbol(token: str, table: SymbolTable) -> tuple[str | None, tuple[str, ...]]:
    return _resolve_token(_clean(token), table)


def _resolve_token(token: str, table: SymbolTable) -> tuple[str | None, tuple[str, ...]]:
    text = token.strip()
    if not text:
        return None, ()
    suffix = _SUFFIX.match(text)
    if suffix:
        symbol = f"{suffix.group('code')}.{suffix.group('exchange').upper()}"
        return (symbol, ()) if symbol in table.names else (None, ())
    prefix = _PREFIX.match(text)
    if prefix:
        symbol = f"{prefix.group('code')}.{prefix.group('exchange').upper()}"
        return (symbol, ()) if symbol in table.names else (None, ())
    if _BARE_CODE.match(text):
        return _unique(table.by_code.get(text, ()))
    key = text.lower()
    candidates = tuple(sorted(set(table.by_name.get(key, ())) | set(table.by_alias.get(key, ()))))
    return _unique(candidates)


def _unique(candidates: Sequence[str]) -> tuple[str | None, tuple[str, ...]]:
    unique = tuple(dict.fromkeys(candidates))
    if len(unique) == 1:
        return unique[0], ()
    return None, unique


def _clean(value: str) -> str:
    # Excel 导出的 CSV 常带 BOM，首个代码不能因此变成未知项
    return value.strip().lstrip("\ufeff").strip("\"'").strip().lstrip("\ufeff")


def all_tables(
    rows: Iterable[Mapping[str, Any]],
    aliases: Mapping[str, Sequence[str]] | None = None,
) -> SymbolTable:
    """测试/离线用：直接从行集合建表，不连库。"""
    by_code: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    names: dict[str, str] = {}
    for row in rows:
        symbol = str(row["symbol"]).upper()
        name = str(row.get("name") or "")
        names[symbol] = name
        by_code.setdefault(symbol.split(".", 1)[0], []).append(symbol)
        if name.strip():
            by_name.setdefault(name.strip().lower(), []).append(symbol)
    by_alias: dict[str, list[str]] = {}
    for symbol, values in (aliases or {}).items():
        if str(symbol).upper() not in names:
            continue
        for alias in values:
            by_alias.setdefault(str(alias).strip().lower(), []).append(str(symbol).upper())
    return SymbolTable(
        names=names,
        by_code={key: tuple(sorted(set(value))) for key, value in by_code.items()},
        by_name={key: tuple(sorted(set(value))) for key, value in by_name.items()},
        by_alias={key: tuple(sorted(set(value))) for key, value in by_alias.items()},
    )


__all__ = [
    "ImportResolution",
    "SymbolTable",
    "all_tables",
    "load_symbol_table",
    "resolve_import",
    "resolve_symbol",
    "tokenize_import",
]
