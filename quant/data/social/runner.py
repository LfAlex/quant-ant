"""社区采集编排（票 67）：脚本与日终链路共用。

一条 (platform, quotes, symbol, biz_date) 对应一次尝试；连续 `blocked` 达阈值后该平台本轮
熔断，剩余目标记 `skipped`（不把整批标成失败）。`resume` 跳过已确定答复（ok/empty/skipped）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from time import perf_counter
from typing import Any

from psycopg.connection import Connection

from quant.core.logger import logger
from quant.core.version import code_version as current_code_version
from quant.data.social.base import (
    SHANGHAI,
    STOCK_RANK_BOARDS,
    AuthorMeta,
    AuthorStat,
    SocialAttempt,
    derive_title,
)
from quant.data.social.providers import SocialProvider
from quant.data.social.store import (
    day_window,
    existing_post_ids,
    load_attempts,
    load_known_post_ids,
    load_scores,
    load_watches,
    record_attempt,
    record_watch_result,
    save_stock_ranks,
    save_stock_topics,
    store_comments,
    store_posts,
    upsert_author_meta,
    upsert_author_stat,
)
from quant.data.social.transport import error_kind_of
from quant.notify.base import NotifyMessage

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
    comments: int = 0
    topics: int = 0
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
            "comments": self.comments,
            "topics": self.topics,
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
    progress: Callable[[int, int], None] | None = None,
) -> SocialRunReport:
    """发现阶段：活跃个股 → 讨论页 → 帖子。返回本轮统计，不向调用方抛异常。

    `progress(done, total)` 用于长批次实时上报；默认约每 5% 调一次，最后一只必报。
    """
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

    total = len(symbols)
    progress_step = max(1, total // 20)
    for index, symbol in enumerate(symbols, start=1):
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
            if not dry_run and outcome.authors:
                # 热榜顺带带回的作者资料（同花顺主页 user_code）与新帖无关，空结果也要刷新。
                upsert_author_meta(conn, outcome.authors)
            report.inserted += inserted
            report.fetched += len(outcome.items)

            # 评论/话题是热榜的附属产物：单独记台账，但不参与帖子 ok/empty 统计。
            if outcome.comments or outcome.topics:
                if not dry_run:
                    report.comments += store_comments(conn, outcome.comments)
                    report.topics += save_stock_topics(conn, outcome.topics)
                else:
                    report.comments += len(outcome.comments)
                    report.topics += len(outcome.topics)
                if not dry_run:
                    for kind, entries in (
                        ("comments", outcome.comments),
                        ("topic", outcome.topics),
                    ):
                        record_attempt(
                            conn,
                            SocialAttempt(
                                platform=platform,
                                target_kind=kind,
                                target_id=symbol,
                                provider=provider.name,
                                biz_date=biz_date,
                                status="ok" if entries else "empty",
                                items=len(entries),
                                duration_ms=duration_ms,
                                code_version=version,
                                detail={"error": outcome.error},
                            ),
                        )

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

        if progress is not None and (index % progress_step == 0 or index == total):
            progress(index, total)

    return report


@dataclass
class SocialRankReport:
    """人气个股榜采集统计：每个 (平台, 榜单口径) 一条尝试台账。"""

    rank_date: date
    boards: int = 0
    rows: int = 0
    ok: int = 0
    empty: int = 0
    failed: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank_date": self.rank_date.isoformat(),
            "boards": self.boards,
            "rows": self.rows,
            "ok": self.ok,
            "empty": self.empty,
            "failed": self.failed,
            "failures": self.failures[:10],
        }


def run_social_stock_rank(
    conn: Connection,
    providers: Sequence[SocialProvider],
    *,
    rank_date: date,
    boards: Sequence[str] | None = None,
    dry_run: bool = False,
) -> SocialRankReport:
    """采集平台公开人气榜；单个榜单失败只记台账，不拖垮其它榜单。"""
    report = SocialRankReport(rank_date=rank_date)
    version = current_code_version()
    for provider in providers:
        wanted = (
            [b for b in boards if b in STOCK_RANK_BOARDS.get(provider.platform, ())]
            if boards
            else list(STOCK_RANK_BOARDS.get(provider.platform, ()))
        )
        for board in wanted:
            report.boards += 1
            started = perf_counter()
            try:
                rows = provider.rank_stocks(board, rank_date)
                status, error, kind = ("ok" if rows else "empty"), None, None
            except Exception as exc:  # noqa: BLE001 - 榜单失败不中断整批
                rows, status = [], "failed"
                error, kind = f"{type(exc).__name__}: {exc}", error_kind_of(exc)
                report.failures.append(
                    {"platform": provider.platform, "board": board, "error": error}
                )
            if status == "ok":
                report.ok += 1
                if not dry_run:
                    report.rows += save_stock_ranks(conn, rows)
            elif status == "empty":
                report.empty += 1
            else:
                report.failed += 1
            if not dry_run:
                record_attempt(
                    conn,
                    SocialAttempt(
                        platform=provider.platform,
                        target_kind="rank",
                        target_id=board,
                        provider=provider.name,
                        biz_date=rank_date,
                        status=status,
                        error_kind=kind,
                        items=len(rows),
                        duration_ms=int((perf_counter() - started) * 1000),
                        code_version=version,
                        detail={"board": board, "error": error},
                    ),
                )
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
class SocialWatchReport:
    """博主发言监听：首次检查只建基线，之后按库里没有的帖子判定新发言。"""

    biz_date: date
    authors: int = 0
    baseline: int = 0
    new_items: int = 0
    inserted: int = 0
    ok: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    blocked: int = 0
    notified: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "biz_date": self.biz_date.isoformat(),
            "authors": self.authors,
            "baseline": self.baseline,
            "new_items": self.new_items,
            "inserted": self.inserted,
            "ok": self.ok,
            "empty": self.empty,
            "failed": self.failed,
            "skipped": self.skipped,
            "blocked": self.blocked,
            "notified": self.notified,
            "failures": self.failures[:10],
        }


def run_social_watch(
    conn: Connection,
    providers: Sequence[SocialProvider],
    *,
    biz_date: date,
    authors: Sequence[dict[str, Any]] | None = None,
    pages: int = 1,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    max_consecutive_failures: int = DEFAULT_FAILURE_STREAK,
    dry_run: bool = False,
    notify: Callable[[NotifyMessage], Any] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> SocialWatchReport:
    """逐个监听博主拉主页时间线；首轮建基线不发提醒，之后只提醒库里没有的帖子。"""
    by_platform = {provider.platform: provider for provider in providers}
    targets = [
        target
        for target in (authors if authors is not None else load_watches(conn))
        if str(target.get("platform", "")) in by_platform
    ]
    report = SocialWatchReport(biz_date=biz_date, authors=len(targets))
    if not targets:
        return report
    now = datetime.now(SHANGHAI)
    since = now - timedelta(days=max(1, int(lookback_days)))
    version = current_code_version()
    blocked_streak: dict[str, int] = {}
    total = len(targets)
    for index, target in enumerate(targets, start=1):
        platform = str(target["platform"])
        provider = by_platform[platform]
        author_id = str(target["author_id"])
        author_name = str(target.get("author_name") or "")
        profile_url = str(target.get("profile_url") or "")
        baseline = target.get("baseline_at") is None
        if blocked_streak.get(platform, 0) >= max_consecutive_failures:
            report.skipped += 1
            if progress is not None and (index % max(1, total // 20) == 0 or index == total):
                progress(index, total)
            continue
        started = perf_counter()
        try:
            outcome = provider.timeline(  # type: ignore[attr-defined]
                author_id,
                pages=pages,
                since=since,
                until=now,
                author_name=author_name,
                profile_url=profile_url,
                post_id=str(target.get("latest_post_id") or "") or None,
                post_url=str(target.get("latest_post_url") or "") or None,
            )
        except Exception as exc:  # noqa: BLE001 - 单个博主失败不中断整批
            kind = error_kind_of(exc)
            report.failed += 1
            if kind == "blocked":
                report.blocked += 1
                blocked_streak[platform] = blocked_streak.get(platform, 0) + 1
            report.failures.append(
                {
                    "platform": platform,
                    "author_id": author_id,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            if not dry_run:
                record_attempt(
                    conn,
                    SocialAttempt(
                        platform=platform,
                        target_kind="timeline",
                        target_id=author_id,
                        provider=provider.name,
                        biz_date=biz_date,
                        status="failed",
                        error_kind=kind,
                        duration_ms=int((perf_counter() - started) * 1000),
                        code_version=version,
                    ),
                )
                record_watch_result(
                    conn,
                    platform=platform,
                    author_id=author_id,
                    status="failed",
                    checked_at=now,
                    error=f"{type(exc).__name__}: {exc}",
                )
            continue
        blocked_streak[platform] = 0
        posts = [post for post in outcome.items if since <= post.published_at <= now]
        known = existing_post_ids(
            conn, platform=platform, post_ids=[post.post_id for post in posts]
        )
        missing = [post for post in posts if post.post_id not in known]
        if not dry_run:
            report.inserted += store_posts(conn, posts)
            upsert_author_meta(conn, outcome.authors)
        if outcome.status == "empty":
            report.empty += 1
        else:
            report.ok += 1
        if baseline:
            report.baseline += 1
        elif missing:
            report.new_items += len(missing)
            if notify is not None and not dry_run:
                newest = missing[0]
                lines = [
                    f"{post.published_at:%m-%d %H:%M} "
                    f"{post.title or derive_title(post.body or '') or post.post_id} "
                    f"{post.url}"
                    for post in missing[:3]
                ]
                if len(missing) > 3:
                    lines.append(f"另有 {len(missing) - 3} 条")
                message = NotifyMessage(
                    kind="alert",
                    title=f"[{platform}] {author_name or author_id} 发布了 {len(missing)} 条新帖",
                    text="\n".join(lines),
                    trade_date=biz_date,
                    dedupe_key=f"social_watch:{platform}:{author_id}:{newest.post_id}",
                    meta={
                        "platform": platform,
                        "author_id": author_id,
                        "author_name": author_name,
                        "post_ids": [post.post_id for post in missing[:20]],
                        "profile_url": profile_url,
                    },
                )
                try:
                    result = notify(message)
                    report.notified += 1 if getattr(result, "ok", True) else 0
                except Exception as exc:  # noqa: BLE001 - 通知失败不影响采集
                    logger.error("博主监听提醒发送失败 {} {}：{}", platform, author_id, exc)
        if not dry_run:
            record_watch_result(
                conn,
                platform=platform,
                author_id=author_id,
                status=outcome.status,
                checked_at=now,
                establish_baseline=baseline,
                new_count=0 if baseline else len(missing),
                new_at=max((post.published_at for post in missing), default=None),
            )
            record_attempt(
                conn,
                SocialAttempt(
                    platform=platform,
                    target_kind="timeline",
                    target_id=author_id,
                    provider=provider.name,
                    biz_date=biz_date,
                    status=outcome.status,
                    error_kind=outcome.error_kind,
                    items=len(posts),
                    duration_ms=int((perf_counter() - started) * 1000),
                    code_version=version,
                ),
            )
        if progress is not None and (index % max(1, total // 20) == 0 or index == total):
            progress(index, total)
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
    profile_urls: Mapping[str, str] | None = None,
    max_consecutive_failures: int = DEFAULT_FAILURE_STREAK,
    dry_run: bool = False,
) -> SocialSnapshotReport:
    """周频粉丝快照：榜单先来（2 个请求覆盖头部），再逐作者补主页。

    榜单已覆盖的作者**不再打主页**，否则主页拿不到粉丝数会把榜单真值覆盖成 NULL。
    同花顺按数字 `uid` 直查资料接口，淘股吧走移动端用户卡片。
    """
    report = SocialSnapshotReport(stat_date=stat_date, platform=provider.platform)
    version = current_code_version()
    metas: list[AuthorMeta] = []
    stats: list[AuthorStat] = []
    covered: set[str] = set()
    profile_urls = profile_urls or {}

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
            meta = provider.author_meta(
                author_id,
                profile_url=profile_urls.get(author_id),
            )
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
    "SocialRankReport",
    "SocialRunReport",
    "SocialSnapshotReport",
    "SocialTrackReport",
    "SocialWatchReport",
    "run_social_discover",
    "run_social_stock_rank",
    "run_social_snapshot",
    "run_social_track",
    "run_social_watch",
]
