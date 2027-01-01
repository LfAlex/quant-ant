"""帖子正文补采与一帖多股标注（票 72）。

三个边界：

1. **限额白名单**：只补采「Top 作者时间线或高互动」的帖子，单次请求数可配；
   同作者 + 时间窗 + 同标题先去重，避免刷屏帖放大请求与 LLM 成本。
2. **幂等**：补采尝试落 `social_fetch_attempt(target_kind='post')`，当天重跑不重复请求；
   正文一旦补全（`detail_status='ok'`），列表层摘要不再覆盖。
3. **置信分层**：`attr`（平台原生标签）> `tag`（正文 `$股票$` 标签）> `title`（标题匹配）。
   `title` 只用于页面检索，因子计算显式排除（见 `quant/factor/factors/social.py`）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, LiteralString

from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.social.base import (
    SHANGHAI,
    PostDetail,
    SocialAttempt,
    ticker_to_symbol,
)
from quant.data.social.holdings import CODE_PATTERN, load_stock_lexicon
from quant.data.social.store import (
    mark_detail_failed,
    record_attempt,
    replace_post_symbols,
    save_post_detail,
)

STOCK_TAG_RE = re.compile(r"\$[^$\n]{1,32}\((\d{6})\)\$")
_TITLE_NOISE_RE = re.compile(r"[^\w\u4e00-\u9fff]+")

SOURCE_CONFIDENCE = {"attr": 1.0, "tag": 0.9, "title": 0.5}


@dataclass(frozen=True)
class DetailTarget:
    platform: str
    post_id: str
    author_id: str
    url: str
    published_at: datetime
    title: str = ""
    symbol: str | None = None
    view_count: int = 0
    reply_count: int = 0
    useful_count: int = 0

    @property
    def engagement(self) -> int:
        return self.view_count + 3 * self.reply_count + 2 * self.useful_count


@dataclass
class ContentReport:
    selected: int = 0
    fetched: int = 0
    empty: int = 0
    failed: int = 0
    duplicates: int = 0
    symbols: int = 0
    errors: list[str] = field(default_factory=list)
    sources: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "selected": self.selected,
            "fetched": self.fetched,
            "empty": self.empty,
            "failed": self.failed,
            "duplicates": self.duplicates,
            "symbols": self.symbols,
            "errors": self.errors[:10],
            "sources": dict(self.sources),
        }


def _title_key(title: str) -> str:
    text = str(title or "")
    text = re.sub(r"\$[^$\n]{1,32}\(\d{6}\)\$", "", text)
    return _TITLE_NOISE_RE.sub("", text)[:60]


def _detailable(platform: str, url: str) -> bool:
    text = str(url or "")
    if platform == "taoguba":
        return "/a/" in text or "shuoID=" in text
    if platform == "ths":
        return "contentId" in text
    return False


def _top_author_ranks(conn: Connection, *, top_n: int) -> set[tuple[str, str]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (platform, author_id)
                   platform, author_id, rank
            FROM social_author_score
            ORDER BY platform, author_id, score_date DESC
            """
        )
        return {
            (str(platform), str(author_id))
            for platform, author_id, rank in cur.fetchall()
            if rank is not None and int(rank) <= top_n
        }


def _attempted_today(conn: Connection, biz_date: date) -> set[tuple[str, str]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT platform, target_id FROM social_fetch_attempt
            WHERE target_kind = 'post' AND biz_date = %s
            """,
            (biz_date,),
        )
        return {(str(platform), str(target)) for platform, target in cur.fetchall()}


def select_detail_targets(
    conn: Connection,
    *,
    platforms: Sequence[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
    author_top_n: int = 50,
    min_views: int = 1000,
    min_useful: int = 5,
    min_replies: int = 5,
    dedupe_hours: float = 6.0,
    biz_date: date | None = None,
) -> tuple[list[DetailTarget], list[tuple[DetailTarget, DetailTarget]]]:
    """返回 (待补采目标, 去重被折叠的帖子)。`limit` 只限制真正要发出去的请求数。"""
    enabled = [p for p in (platforms or ("taoguba", "ths")) if p]
    day = biz_date or datetime.now(SHANGHAI).date()
    top_authors = _top_author_ranks(conn, top_n=max(1, int(author_top_n)))
    attempted = _attempted_today(conn, day)
    clauses: list[LiteralString] = [
        "p.platform = ANY(%s)",
        "p.detail_status IS DISTINCT FROM 'ok'",
    ]
    params: list[Any] = [enabled]
    if since is not None:
        clauses.append("p.published_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("p.published_at <= %s")
        params.append(until)
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT p.platform, p.post_id, p.author_id, p.url, p.published_at,
                   COALESCE(p.title, ''), p.symbol,
                   COALESCE(p.view_count, 0), COALESCE(p.reply_count, 0),
                   COALESCE(p.useful_count, 0)
            FROM social_post p
            WHERE {" AND ".join(clauses)}
            ORDER BY p.published_at ASC
            """,
            params,
        )
        rows = cur.fetchall()

    candidates: list[DetailTarget] = []
    for row in rows:
        platform, post_id, author_id, url, published, title, symbol = row[:7]
        views, replies, useful = (int(value or 0) for value in row[7:10])
        if not _detailable(str(platform), str(url)):
            continue
        if (str(platform), str(post_id)) in attempted:
            continue
        whitelisted = (
            (str(platform), str(author_id)) in top_authors
            or views >= min_views
            or useful >= min_useful
            or replies >= min_replies
        )
        if not whitelisted:
            continue
        candidates.append(
            DetailTarget(
                platform=str(platform),
                post_id=str(post_id),
                author_id=str(author_id),
                url=str(url),
                published_at=published,
                title=str(title or ""),
                symbol=str(symbol) if symbol else None,
                view_count=views,
                reply_count=replies,
                useful_count=useful,
            )
        )

    window = timedelta(hours=max(0.1, float(dedupe_hours)))
    clusters: list[list[DetailTarget]] = []
    active: dict[tuple[str, str, str], list[DetailTarget]] = {}
    for target in candidates:
        key = _title_key(target.title)
        if not key:
            clusters.append([target])
            continue
        group = (target.platform, target.author_id, key)
        cluster = active.get(group)
        if cluster is not None and target.published_at - cluster[-1].published_at <= window:
            cluster.append(target)
            continue
        started = [target]
        active[group] = started
        clusters.append(started)

    duplicates: list[tuple[DetailTarget, DetailTarget]] = []
    chosen: list[DetailTarget] = []
    for cluster in clusters:
        # 代表取互动最高；并列时取最早，保证重跑选择稳定。
        rep = max(cluster, key=lambda item: (item.engagement, -item.published_at.timestamp()))
        chosen.append(rep)
        duplicates.extend((item, rep) for item in cluster if item is not rep)
    chosen.sort(key=lambda item: (-item.engagement, item.published_at))
    return chosen[: max(1, int(limit))], duplicates


def _add(best: dict[str, tuple[float, str]], symbol: str | None, source: str) -> None:
    if not symbol:
        return
    confidence = SOURCE_CONFIDENCE[source]
    current = best.get(symbol)
    if current is None or confidence > current[0]:
        best[symbol] = (confidence, source)


def _title_symbols(
    text: str,
    *,
    by_name: Mapping[str, str],
    by_code: Mapping[str, str],
    max_hits: int = 5,
) -> list[tuple[int, str]]:
    """标题匹配：长名优先、重叠不重复；只在标题层用，因子计算会排除。"""
    found: list[tuple[int, str]] = []
    covered: list[tuple[int, int]] = []
    for match in CODE_PATTERN.finditer(text):
        symbol = by_code.get(match.group(1))
        if symbol:
            found.append((match.start(), symbol))
            covered.append((match.start(), match.end()))
    for length in (6, 5, 4, 3, 2):
        for start in range(len(text) - length + 1):
            end = start + length
            if any(start < stop and end > begin for begin, stop in covered):
                continue
            symbol = by_name.get(text[start:end])
            if symbol:
                found.append((start, symbol))
                covered.append((start, end))
    found.sort(key=lambda item: item[0])
    return found[: max(1, int(max_hits))]


def build_symbol_rows(
    detail: PostDetail,
    *,
    title: str | None,
    by_name: Mapping[str, str],
    by_code: Mapping[str, str],
) -> list[dict[str, Any]]:
    """按 attr > tag > title 归并一帖多股；无法映射到 stock 表的名称直接丢弃。"""
    best: dict[str, tuple[float, str]] = {}
    for stock in detail.stocks:
        symbol = stock.symbol
        if symbol is None and stock.name:
            symbol = by_name.get(stock.name)
        _add(best, symbol, stock.source)

    for code in STOCK_TAG_RE.findall(detail.body):
        symbol = by_code.get(code) or ticker_to_symbol(code)
        _add(best, symbol, "tag")

    for _pos, symbol in _title_symbols(str(title or ""), by_name=by_name, by_code=by_code):
        _add(best, symbol, "title")

    return [
        {"symbol": symbol, "confidence": confidence, "source": source}
        for symbol, (confidence, source) in sorted(best.items())
    ]


def annotate_posts(
    conn: Connection,
    *,
    platforms: Sequence[str] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 2000,
) -> dict[str, int]:
    """读库重标注（正文补采后调用）；整集替换保证幂等。"""
    enabled = [p for p in (platforms or ("taoguba", "ths")) if p]
    clauses: list[LiteralString] = ["platform = ANY(%s)"]
    params: list[Any] = [enabled]
    if since is not None:
        clauses.append("published_at >= %s")
        params.append(since)
    if until is not None:
        clauses.append("published_at <= %s")
        params.append(until)
    params.append(max(1, int(limit)))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT platform, post_id, COALESCE(title, ''), COALESCE(body, ''),
                   COALESCE(raw, '{{}}'::jsonb)
            FROM social_post
            WHERE {" AND ".join(clauses)}
            ORDER BY published_at DESC
            LIMIT %s
            """,
            params,
        )
        rows = cur.fetchall()
    by_name, by_code = load_stock_lexicon(conn)
    sources: dict[str, int] = {}
    total = 0
    for platform, post_id, title, body, raw in rows:
        stocks = []
        detail = raw.get("detail") if isinstance(raw, Mapping) else None
        if isinstance(detail, Mapping):
            for item in detail.get("stocks") or []:
                if not isinstance(item, Mapping):
                    continue
                symbol = str(item.get("symbol") or "").strip().upper() or None
                stocks.append(
                    _Ref(
                        symbol=symbol,
                        name=str(item.get("name") or ""),
                        source=str(item.get("source") or "tag"),
                    )
                )
        payload = PostDetail(
            platform=str(platform),
            post_id=str(post_id),
            body=str(body or ""),
            title=str(title or ""),
            stocks=tuple(stocks),
        )
        symbol_rows = build_symbol_rows(
            payload, title=str(title or ""), by_name=by_name, by_code=by_code
        )
        replace_post_symbols(conn, str(platform), str(post_id), symbol_rows)
        total += len(symbol_rows)
        for item in symbol_rows:
            sources[item["source"]] = sources.get(item["source"], 0) + 1
    return {"posts": len(rows), "symbols": total, **sources}


@dataclass(frozen=True)
class _Ref:
    """内部用的轻量股票引用；避免为历史 raw 反序列化再构造完整类型。"""

    symbol: str | None
    name: str
    source: str


def backfill_details(
    conn: Connection,
    providers: Mapping[str, Any],
    *,
    limit: int = 50,
    since: datetime | None = None,
    platforms: Sequence[str] | None = None,
    author_top_n: int = 50,
    min_views: int = 1000,
    min_useful: int = 5,
    min_replies: int = 5,
    dedupe_hours: float = 6.0,
    biz_date: date | None = None,
) -> ContentReport:
    """按白名单补采正文；每个目标先落尝试台账，成功后再合并正文与标注。"""
    day = biz_date or datetime.now(SHANGHAI).date()
    enabled = list(platforms) if platforms is not None else list(providers)
    targets, duplicates = select_detail_targets(
        conn,
        platforms=enabled,
        since=since,
        limit=limit,
        author_top_n=author_top_n,
        min_views=min_views,
        min_useful=min_useful,
        min_replies=min_replies,
        dedupe_hours=dedupe_hours,
        biz_date=day,
    )
    report = ContentReport(selected=len(targets))
    selected_ids = {(item.platform, item.post_id) for item in targets}
    recorded = [
        (duplicate, representative)
        for duplicate, representative in duplicates
        if (representative.platform, representative.post_id) in selected_ids
    ]
    report.duplicates = len(recorded)
    by_name, by_code = load_stock_lexicon(conn)

    for duplicate, representative in recorded:
        record_attempt(
            conn,
            SocialAttempt(
                platform=duplicate.platform,
                target_kind="post",
                target_id=duplicate.post_id,
                provider=duplicate.platform,
                biz_date=day,
                status="skipped",
                detail={
                    "reason": "duplicate_title",
                    "representative": representative.post_id,
                },
            ),
        )

    for target in targets:
        provider = providers.get(target.platform)
        if provider is None:
            report.errors.append(f"{target.platform}: 未配置 provider")
            continue
        started = datetime.now(SHANGHAI)
        try:
            detail = provider.post_detail(target.post_id, url=target.url)
        except Exception as exc:  # noqa: BLE001 - 单帖失败不中断整批
            kind = getattr(exc, "kind", "parse") if isinstance(exc, Exception) else "parse"
            logger.warning("正文补采失败 {} {}：{}", target.platform, target.post_id, exc)
            mark_detail_failed(conn, target.platform, target.post_id, str(exc))
            record_attempt(
                conn,
                SocialAttempt(
                    platform=target.platform,
                    target_kind="post",
                    target_id=target.post_id,
                    provider=target.platform,
                    biz_date=day,
                    status="failed",
                    error_kind=kind
                    if kind
                    in {
                        "blocked",
                        "parse",
                        "network",
                        "auth",
                        "browser_unavailable",
                        "cookie_stale",
                    }
                    else "parse",
                    detail={"error": str(exc)[:300]},
                ),
            )
            report.failed += 1
            report.errors.append(f"{target.platform}:{target.post_id}: {exc}")
            continue

        if not detail.body:
            record_attempt(
                conn,
                SocialAttempt(
                    platform=target.platform,
                    target_kind="post",
                    target_id=target.post_id,
                    provider=target.platform,
                    biz_date=day,
                    status="empty",
                ),
            )
            report.empty += 1
            continue

        save_post_detail(conn, detail)
        symbol_rows = build_symbol_rows(
            detail, title=detail.title or target.title, by_name=by_name, by_code=by_code
        )
        replace_post_symbols(conn, target.platform, target.post_id, symbol_rows)
        record_attempt(
            conn,
            SocialAttempt(
                platform=target.platform,
                target_kind="post",
                target_id=target.post_id,
                provider=target.platform,
                biz_date=day,
                status="ok",
                items=1,
                duration_ms=int((datetime.now(SHANGHAI) - started).total_seconds() * 1000),
                detail={
                    "body_chars": len(detail.body),
                    "stocks": [item["symbol"] for item in symbol_rows],
                },
            ),
        )
        report.fetched += 1
        report.symbols += len(symbol_rows)
        for item in symbol_rows:
            report.sources[item["source"]] = report.sources.get(item["source"], 0) + 1
    conn.commit()
    return report


__all__ = [
    "ContentReport",
    "DetailTarget",
    "annotate_posts",
    "backfill_details",
    "build_symbol_rows",
    "select_detail_targets",
]
