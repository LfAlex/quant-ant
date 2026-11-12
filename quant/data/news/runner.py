"""新闻抓取编排（票 62）：脚本与日终链路共用。

一条 (scope, symbol, provider, until) 组合对应一次尝试；连续失败达到阈值后该 provider 本轮熔断，
剩余组合记 `skipped`（不把整批标成失败）。`resume` 跳过已确定答复（ok/empty/skipped）的组合。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from time import perf_counter
from typing import Any

from psycopg.connection import Connection

from quant.core.version import code_version as current_code_version
from quant.data.news.base import FetchOutcome, NewsAttempt
from quant.data.news.providers import NewsProvider
from quant.data.news.store import (
    day_window,
    load_attempts,
    record_attempt,
    store_items,
)


@dataclass
class NewsRunReport:
    trade_date: date
    providers: list[str] = field(default_factory=list)
    symbols: int = 0
    attempts: int = 0
    ok: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    inserted: int = 0
    fetched: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    batch: str | None = None

    @property
    def failure_ratio(self) -> float:
        evaluated = self.ok + self.empty + self.failed
        if evaluated <= 0:
            return 0.0
        return (self.empty + self.failed) / evaluated

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "providers": list(self.providers),
            "symbols": self.symbols,
            "attempts": self.attempts,
            "ok": self.ok,
            "empty": self.empty,
            "failed": self.failed,
            "skipped": self.skipped,
            "inserted": self.inserted,
            "fetched": self.fetched,
            "failure_ratio": round(self.failure_ratio, 4),
            "failures": self.failures[:10],
            "batch": self.batch,
        }


def _symbol_names(conn: Connection, symbols: Sequence[str]) -> dict[str, str]:
    if not symbols:
        return {}
    with conn.cursor() as cur:
        cur.execute("SELECT symbol, name FROM stock WHERE symbol = ANY(%s)", (list(symbols),))
        return {str(row[0]): str(row[1] or "") for row in cur.fetchall()}


def _resumed(conn: Connection, trade_date: date) -> set[tuple[str, str, str]]:
    done: set[tuple[str, str, str]] = set()
    for item in load_attempts(conn, trade_date=trade_date, latest_only=True):
        if item["status"] in {"ok", "empty", "skipped"}:
            done.add((item["provider"], item["scope"], item["symbol"] or ""))
    return done


def run_news_ingest(
    conn: Connection,
    providers: Sequence[NewsProvider],
    *,
    trade_date: date,
    symbols: Sequence[str] = (),
    lookback_days: int = 3,
    since: datetime | None = None,
    limit: int = 20,
    batch: str | None = None,
    resume: bool = False,
    market: bool = True,
    max_consecutive_failures: int = 3,
    dry_run: bool = False,
) -> NewsRunReport:
    """抓取并落库；返回本轮统计。无 provider 时直接返回空报告（脚本据此退出码 3）。"""
    report = NewsRunReport(
        trade_date=trade_date,
        providers=[provider.name for provider in providers],
        symbols=len(symbols),
        batch=batch,
    )
    if not providers:
        return report

    _, until = day_window(trade_date)
    since = since or (until - timedelta(days=max(1, int(lookback_days))))
    names = _symbol_names(conn, symbols)
    resumed = _resumed(conn, trade_date) if resume else set()
    version = current_code_version()

    combos: list[tuple[str, str | None]] = []
    if market:
        combos.append(("market", None))
    combos.extend(("symbol", symbol) for symbol in symbols)

    consecutive: dict[str, int] = {provider.name: 0 for provider in providers}
    tripped: set[str] = set()

    for scope, symbol in combos:
        for provider in providers:
            key = (provider.name, scope, symbol or "")
            if key in resumed:
                report.skipped += 1
                continue
            if provider.name in tripped:
                _record(
                    conn,
                    report,
                    NewsAttempt(
                        scope=scope,
                        symbol=symbol,
                        provider=provider.name,
                        status="skipped",
                        until_ts=until,
                        since_ts=since,
                        error="连续失败熔断",
                        batch=batch,
                        code_version=version,
                    ),
                    dry_run=dry_run,
                )
                continue

            started = perf_counter()
            outcome = _fetch(provider, symbol, names.get(symbol or ""), since, until, limit)
            duration_ms = int((perf_counter() - started) * 1000)
            inserted = 0
            if not dry_run and outcome.items:
                inserted = store_items(conn, outcome.items)
            report.inserted += inserted
            report.fetched += len(outcome.items)
            _record(
                conn,
                report,
                NewsAttempt(
                    scope=scope,
                    symbol=symbol,
                    provider=provider.name,
                    status=outcome.status,
                    item_rows=len(outcome.items),
                    since_ts=since,
                    until_ts=until,
                    duration_ms=duration_ms,
                    error=outcome.error,
                    batch=batch,
                    code_version=version,
                ),
                dry_run=dry_run,
            )
            if outcome.status == "failed":
                consecutive[provider.name] += 1
                if len(report.failures) < 20:
                    report.failures.append(
                        {
                            "provider": provider.name,
                            "scope": scope,
                            "symbol": symbol,
                            "error": outcome.error,
                        }
                    )
                if consecutive[provider.name] >= max_consecutive_failures:
                    tripped.add(provider.name)
            else:
                consecutive[provider.name] = 0

    return report


def _fetch(
    provider: NewsProvider,
    symbol: str | None,
    name: str | None,
    since: datetime,
    until: datetime,
    limit: int,
) -> FetchOutcome:
    try:
        return provider.fetch(symbol, name, since, until, limit)
    except Exception as exc:  # noqa: BLE001 - provider 实现缺陷也不能打断整批
        return FetchOutcome(status="failed", error=f"{type(exc).__name__}: {exc}")


def _record(
    conn: Connection,
    report: NewsRunReport,
    attempt: NewsAttempt,
    *,
    dry_run: bool,
) -> None:
    report.attempts += 1
    if attempt.status == "ok":
        report.ok += 1
    elif attempt.status == "empty":
        report.empty += 1
    elif attempt.status == "failed":
        report.failed += 1
    else:
        report.skipped += 1
    if not dry_run:
        record_attempt(conn, attempt)
