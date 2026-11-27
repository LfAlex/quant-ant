"""社区采集编排（票 67）：脚本与日终链路共用。

一条 (platform, quotes, symbol, biz_date) 对应一次尝试；连续 `blocked` 达阈值后该平台本轮
熔断，剩余目标记 `skipped`（不把整批标成失败）。`resume` 跳过已确定答复（ok/empty/skipped）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from time import perf_counter
from typing import Any

from psycopg.connection import Connection

from quant.core.version import code_version as current_code_version
from quant.data.social.base import AuthorMeta, AuthorStat, SocialAttempt
from quant.data.social.providers import SocialProvider
from quant.data.social.store import (
    day_window,
    load_attempts,
    load_known_post_ids,
    load_scores,
    record_attempt,
    store_posts,
    upsert_author_meta,
    upsert_author_stat,
)
from quant.data.social.transport import error_kind_of

DEFAULT_FAILURE_STREAK = 5
DEFAULT_LOOKBACK_DAYS = 3


@dataclass
class SocialRunReport:
    biz_date: date
    platforms: list[str] = field(default_factory=list)
    symbols: int = 0
    attempts: int = 0
    ok: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    inserted: int = 0
    fetched: int = 0
    blocked: int = 0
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
            "biz_date": self.biz_date.isoformat(),
            "platforms": list(self.platforms),
            "symbols": self.symbols,
            "attempts": self.attempts,
            "ok": self.ok,
            "empty": self.empty,
            "failed": self.failed,
            "skipped": self.skipped,
            "inserted": self.inserted,
            "fetched": self.fetched,
            "blocked": self.blocked,
            "failure_ratio": round(self.failure_ratio, 4),
            "failures": self.failures[:10],
            "batch": self.batch,
        }


def _resumed(conn: Connection, biz_date: date) -> set[tuple[str, str]]:
    done: set[tuple[str, str]] = set()
    for row in load_attempts(conn, biz_date=biz_date):
        if row["status"] in {"ok", "empty", "skipped"}:
            done.add((str(row["platform"]), str(row["target_id"])))
    return done


def run_social_discover(
    conn: Connection,
    providers: Sequence[SocialProvider],
    *,
    biz_date: date,
    symbols: Sequence[str] = (),
    pages: int = 3,
    since: datetime | None = None,
    until: datetime | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    batch: str | None = None,
    resume: bool = False,
    max_consecutive_failures: int = DEFAULT_FAILURE_STREAK,
    dry_run: bool = False,
) -> SocialRunReport:
    """发现阶段：活跃个股 → 讨论页 → 帖子。返回本轮统计，不向调用方抛异常。"""
    report = SocialRunReport(
        biz_date=biz_date,
        platforms=[provider.name for provider in providers],
        symbols=len(symbols),
        batch=batch,
    )
    if not providers:
        return report

    _, window_end = day_window(biz_date)
    until = until or window_end
    since = since or (until - timedelta(days=max(1, int(lookback_days))))
    resumed = _resumed(conn, biz_date) if resume else set()
    version = current_code_version()
    blocked_streak: dict[str, int] = {provider.name: 0 for provider in providers}
    tripped: set[str] = set()

    for symbol in symbols:
        for provider in providers:
            platform = provider.platform
            key = (platform, symbol)
            if key in resumed or provider.name in tripped:
                _record(
                    conn,
                    report,
                    SocialAttempt(
                        platform=platform,
                        target_kind="quotes",
                        target_id=symbol,
                        provider=provider.name,
                        biz_date=biz_date,
                        status="skipped",
                        code_version=version,
                        detail={"reason": "resume" if key in resumed else "连续 blocked 熔断"},
                    ),
                    dry_run=dry_run,
                )
                continue

            known = frozenset() if dry_run else load_known_post_ids(conn, platform, symbol)
            started = perf_counter()
            try:
                outcome = provider.discover(
                    symbol,
                    pages=pages,
                    since=since,
                    until=until,
                    known_post_ids=known,
                )
            except Exception as exc:  # noqa: BLE001 - provider 缺陷不能打断整批
                from quant.data.social.base import FetchOutcome

                outcome = FetchOutcome(
                    status="failed",
                    error=f"{type(exc).__name__}: {exc}",
                    error_kind="network",
                )
            duration_ms = int((perf_counter() - started) * 1000)

            inserted = 0
            if not dry_run and outcome.items:
                inserted = store_posts(conn, outcome.items)
            report.inserted += inserted
            report.fetched += len(outcome.items)

            _record(
                conn,
                report,
                SocialAttempt(
                    platform=platform,
                    target_kind="quotes",
                    target_id=symbol,
                    provider=provider.name,
                    biz_date=biz_date,
                    status=outcome.status,
                    error_kind=outcome.error_kind,
                    items=len(outcome.items),
                    duration_ms=duration_ms,
                    code_version=version,
                    detail={"pages": outcome.pages, "error": outcome.error},
                ),
                dry_run=dry_run,
            )

            if outcome.status == "failed":
                if outcome.error_kind == "blocked":
                    report.blocked += 1
                    blocked_streak[provider.name] += 1
                    if blocked_streak[provider.name] >= max(1, int(max_consecutive_failures)):
                        tripped.add(provider.name)
                else:
                    # 解析/网络失败不是风控，不熔断整站，但连续记录供排查
                    blocked_streak[provider.name] = 0
                if len(report.failures) < 20:
                    report.failures.append(
                        {
                            "platform": platform,
                            "symbol": symbol,
                            "error_kind": outcome.error_kind,
                            "error": outcome.error,
                        }
                    )
            else:
                blocked_streak[provider.name] = 0

    return report


@dataclass
class SocialTrackReport:
    """票 69 的跟踪阶段骨架：读评分 Top N，按作者拉时间线。

    本票不接真实 timeline 实现——Provider 尚未提供该能力时明确记 `unimplemented`，
    不假装跑过、不发请求。
    """

    score_date: date
    authors: int = 0
    ok: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    inserted: int = 0
    unimplemented: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "score_date": self.score_date.isoformat(),
            "authors": self.authors,
            "ok": self.ok,
            "empty": self.empty,
            "failed": self.failed,
            "skipped": self.skipped,
            "inserted": self.inserted,
            "unimplemented": self.unimplemented,
        }


def run_social_track(
    conn: Connection,
    provider: Any,
    *,
    score_date: date,
    top_n: int = 150,
    pages: int = 2,
    since: datetime | None = None,
    until: datetime | None = None,
    dry_run: bool = False,
) -> SocialTrackReport:
    """跟踪头部作者；Provider 没有 `timeline` 时直接返回 unimplemented。"""
    report = SocialTrackReport(score_date=score_date)
    if not hasattr(provider, "timeline"):
        report.unimplemented = True
        return report
    ranked = load_scores(conn, score_date, platform=provider.platform, limit=max(1, int(top_n)))
    report.authors = len(ranked)
    _, window_end = day_window(score_date)
    until = until or window_end
    version = current_code_version()
    for row in ranked:
        author_id = str(row["author_id"])
        try:
            outcome = provider.timeline(author_id, pages=pages, since=since, until=until)
        except Exception as exc:  # noqa: BLE001
            outcome = None
            report.failed += 1
            record_attempt(
                conn,
                SocialAttempt(
                    platform=provider.platform,
                    target_kind="timeline",
                    target_id=author_id,
                    provider=provider.name,
                    biz_date=score_date,
                    status="failed",
                    error_kind=error_kind_of(exc),
                    code_version=version,
                ),
            )
            continue
        if outcome.items and not dry_run:
            report.inserted += store_posts(conn, outcome.items)
        if outcome.status == "ok":
            report.ok += 1
        elif outcome.status == "empty":
            report.empty += 1
        else:
            report.failed += 1
        if not dry_run:
            record_attempt(
                conn,
                SocialAttempt(
                    platform=provider.platform,
                    target_kind="timeline",
                    target_id=author_id,
                    provider=provider.name,
                    biz_date=score_date,
                    status=outcome.status,
                    error_kind=outcome.error_kind,
                    items=len(outcome.items),
                    code_version=version,
                ),
            )
    return report


@dataclass
class SocialSnapshotReport:
    """票 68：粉丝快照统计。`unknown` = 主页没拿到粉丝数，不是失败。"""

    stat_date: date
    platform: str = "taoguba"
    rank_authors: int = 0
    profiles: int = 0
    known: int = 0
    unknown: int = 0
    failed: int = 0
    skipped: int = 0
    written: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stat_date": self.stat_date.isoformat(),
            "platform": self.platform,
            "rank_authors": self.rank_authors,
            "profiles": self.profiles,
            "known": self.known,
            "unknown": self.unknown,
            "failed": self.failed,
            "skipped": self.skipped,
            "written": self.written,
            "failures": self.failures[:10],
        }


def run_social_snapshot(
    conn: Connection,
    provider: Any,
    *,
    stat_date: date,
    author_ids: Sequence[str] = (),
    include_rank: bool = True,
    max_consecutive_failures: int = DEFAULT_FAILURE_STREAK,
    dry_run: bool = False,
) -> SocialSnapshotReport:
    """周频粉丝快照：榜单先来（2 个请求覆盖头部），再逐作者补主页。

    榜单已覆盖的作者**不再打主页**，否则主页拿不到粉丝数会把榜单真值覆盖成 NULL。
    """
    report = SocialSnapshotReport(stat_date=stat_date, platform=provider.platform)
    version = current_code_version()
    metas: list[AuthorMeta] = []
    stats: list[AuthorStat] = []
    covered: set[str] = set()

    def record(
        target_kind: str, target_id: str, status: str, error_kind: str | None = None
    ) -> None:
        if dry_run:
            return
        record_attempt(
            conn,
            SocialAttempt(
                platform=provider.platform,
                target_kind=target_kind,
                target_id=target_id,
                provider=provider.name,
                biz_date=stat_date,
                status=status,
                error_kind=error_kind,
                code_version=version,
            ),
        )

    if include_rank:
        rank_ok = True
        try:
            ranked = list(provider.rank_authors())
        except Exception as exc:  # noqa: BLE001
            ranked = []
            rank_ok = False
            report.failed += 1
            report.failures.append({"target": "rank", "error": str(exc)})
            record("rank", "all", "failed", error_kind_of(exc))
        report.rank_authors = len(ranked)
        if rank_ok:
            record("rank", "all", "ok" if ranked else "empty")
        for meta in ranked:
            covered.add(meta.author_id)
            metas.append(meta)
            stats.append(
                AuthorStat(
                    provider.platform,
                    meta.author_id,
                    stat_date,
                    meta.fans,
                    meta.posts,
                    meta.source,
                )
            )

    blocked_streak = 0
    tripped = False
    for author_id in author_ids:
        if author_id in covered:
            continue
        report.profiles += 1
        if tripped:
            report.skipped += 1
            record("profile", author_id, "skipped")
            continue
        try:
            meta = provider.author_meta(author_id)
        except Exception as exc:  # noqa: BLE001 - 单个作者失败不中断整批
            kind = error_kind_of(exc)
            report.failed += 1
            report.failures.append({"target": author_id, "error_kind": kind, "error": str(exc)})
            record("profile", author_id, "failed", kind)
            if kind == "blocked":
                blocked_streak += 1
                if blocked_streak >= max(1, int(max_consecutive_failures)):
                    tripped = True
            else:
                blocked_streak = 0
            continue
        blocked_streak = 0
        if meta is None:
            report.unknown += 1
            stats.append(AuthorStat(provider.platform, author_id, stat_date, None, None, "profile"))
            record("profile", author_id, "empty")
        else:
            report.known += 1
            metas.append(meta)
            stats.append(
                AuthorStat(
                    provider.platform,
                    author_id,
                    stat_date,
                    meta.fans,
                    meta.posts,
                    meta.source,
                )
            )
            record("profile", author_id, "ok")

    if not dry_run:
        upsert_author_stat(conn, stats)
        upsert_author_meta(conn, metas)
        report.written = len(stats)
    return report


def _record(
    conn: Connection,
    report: SocialRunReport,
    attempt: SocialAttempt,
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


__all__ = [
    "SocialRunReport",
    "SocialSnapshotReport",
    "SocialTrackReport",
    "run_social_discover",
    "run_social_snapshot",
    "run_social_track",
]
