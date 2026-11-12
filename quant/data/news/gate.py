"""新闻/公告新鲜度门禁（票 62）：pass / warn / fail 三态。

口径对齐票 58/59：
- `empty` 是「抓过且确认没有」，`failed` 是「抓取失败」——两者在台账与门禁里必须分开。
- 当日没有任何抓取尝试 → fail（未验证不等于通过）。
- 全部 provider 抓取失败 → fail；有 provider 答复但零条 → warn；失败占比超阈值 → warn。
- 全部尝试因熔断被跳过（skipped）→ warn，不能读成「抓过且空」。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from psycopg.connection import Connection

from quant.core.jsonutil import jsonable
from quant.data.news.store import day_window, load_attempts

GATE_PASS = "pass"
GATE_WARN = "warn"
GATE_FAIL = "fail"
GATE_STATUSES = (GATE_PASS, GATE_WARN, GATE_FAIL)
DEFAULT_MAX_FAILURE_RATIO = 0.5


@dataclass(frozen=True)
class NewsGate:
    """新闻门禁结果。`providers` 是 provider → {ok/empty/failed/skipped} 计数。"""

    trade_date: date
    status: str
    detail: str
    providers: dict[str, dict[str, int]] = field(default_factory=dict)
    attempts: int = 0
    ok_count: int = 0
    empty: int = 0
    failed: int = 0
    skipped: int = 0
    failure_ratio: float = 0.0
    latest_fetched_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.status not in GATE_STATUSES:
            raise ValueError(f"未知门禁状态：{self.status}")

    @property
    def ok(self) -> bool:
        return self.status == GATE_PASS

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "name": "news",
                "trade_date": self.trade_date,
                "status": self.status,
                "ok": self.ok,
                "detail": self.detail,
                "providers": self.providers,
                "attempts": self.attempts,
                "ok_count": self.ok_count,
                "empty": self.empty,
                "failed": self.failed,
                "skipped": self.skipped,
                "failure_ratio": round(self.failure_ratio, 4),
                "latest_fetched_at": self.latest_fetched_at,
            }
        )


def _latest_fetched(conn: Connection, trade_date: date) -> datetime | None:
    start, end = day_window(trade_date)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(fetched_at) FROM news_item WHERE fetched_at >= %s AND fetched_at < %s",
            (start, end),
        )
        row = cur.fetchone()
    return row[0] if row else None


def _counts(attempts: Sequence[dict[str, Any]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for item in attempts:
        bucket = out.setdefault(
            str(item["provider"]), {"ok": 0, "empty": 0, "failed": 0, "skipped": 0}
        )
        status = str(item["status"])
        if status in bucket:
            bucket[status] += 1
    return dict(sorted(out.items()))


def _detail(providers: dict[str, dict[str, int]], latest: datetime | None) -> str:
    parts = [
        "{name}[ok {ok}/empty {empty}/failed {failed}/skipped {skipped}]".format(
            name=name, **counts
        )
        for name, counts in providers.items()
    ]
    tail = f"｜最近抓取 {latest.isoformat(timespec='seconds')}" if latest else "｜当日无入库新闻"
    return "、".join(parts) + tail if parts else tail.lstrip("｜")


def news_freshness(
    conn: Connection,
    trade_date: date,
    *,
    max_failure_ratio: float = DEFAULT_MAX_FAILURE_RATIO,
) -> NewsGate:
    """按 provider/scope 汇总当日尝试台账，给出三态结论。"""
    attempts = load_attempts(conn, trade_date=trade_date)
    providers = _counts(attempts)
    latest = _latest_fetched(conn, trade_date)
    totals = {
        status: sum(counts[status] for counts in providers.values())
        for status in ("ok", "empty", "failed", "skipped")
    }
    evaluated = totals["ok"] + totals["empty"] + totals["failed"]
    ratio = (totals["empty"] + totals["failed"]) / evaluated if evaluated else 0.0
    detail = _detail(providers, latest)

    if not attempts:
        status = GATE_FAIL
        reason = "当日没有任何抓取尝试，新闻层未经检验（未验证不等于通过）"
    elif evaluated == 0:
        status = GATE_WARN
        reason = "当日全部尝试因熔断被跳过（skipped），既不是抓过也不是抓空"
    elif all(counts["ok"] == 0 and counts["empty"] == 0 for counts in providers.values()):
        status = GATE_FAIL
        reason = "全部 provider 抓取失败（failed）"
    elif totals["ok"] == 0:
        status = GATE_WARN
        reason = "有 provider 正常答复但当日零条新闻（empty），展示层会没有素材"
    elif ratio > max_failure_ratio:
        status = GATE_WARN
        reason = f"空/失败占比 {ratio:.0%} 超过阈值 {max_failure_ratio:.0%}"
    else:
        status = GATE_PASS
        reason = "至少一个 provider 抓到新闻，空/失败占比在阈值内"

    return NewsGate(
        trade_date=trade_date,
        status=status,
        detail=f"{detail}｜{reason}",
        providers=providers,
        attempts=len(attempts),
        ok_count=totals["ok"],
        empty=totals["empty"],
        failed=totals["failed"],
        skipped=totals["skipped"],
        failure_ratio=ratio,
        latest_fetched_at=latest,
    )


__all__ = [
    "DEFAULT_MAX_FAILURE_RATIO",
    "GATE_FAIL",
    "GATE_PASS",
    "GATE_STATUSES",
    "GATE_WARN",
    "NewsGate",
    "news_freshness",
]
