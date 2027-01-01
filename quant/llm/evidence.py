"""LLM 分析证据包（票 64）：把一只票的库内证据组装成稳定 id 的清单。

- id 只由 `kind + 业务键` 组成，验证器可按 id 回到原始表/列重读；
- PIT：新闻与事件只取 `cutoff`（交易日 15:00 Asia/Shanghai）之前可见的行；
- 截断：新闻最多 8 条，总字符预算内先砍新闻再砍因子明细，核心字段永不砍；
- 本模块只读，不写库、不调用模型。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, LiteralString

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.data.lhb_scope import LHB_NET_AMOUNT_SQL
from quant.data.news.base import SHANGHAI
from quant.reporting.decision import DecisionSettings, load_decision

MAX_EVIDENCE_CHARS = 12_000
MAX_NEWS = 8


class EvidenceError(RuntimeError):
    """无法为该票构造证据包（例如当日没有决策卡）。"""


@dataclass(frozen=True)
class EvidenceItem:
    id: str
    kind: str
    table: str
    key: str
    value: Any
    display: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "table": self.table,
            "key": self.key,
            "value": self.value,
            "display": self.display,
        }


@dataclass
class EvidencePack:
    trade_date: date
    symbol: str
    cutoff: str
    items: list[EvidenceItem]
    missing: list[str] = field(default_factory=list)
    data_quality: dict[str, Any] = field(default_factory=dict)
    deterministic_card: dict[str, Any] = field(default_factory=dict)
    market: dict[str, Any] = field(default_factory=dict)

    @property
    def evidence_hash(self) -> str:
        body = {
            "trade_date": self.trade_date.isoformat(),
            "symbol": self.symbol,
            "cutoff": self.cutoff,
            "items": [{"id": item.id, "value": item.value} for item in self.items],
            "missing": self.missing,
            "gates": [
                {"name": gate.get("name"), "status": gate.get("status")}
                for gate in self.data_quality.get("gates") or []
            ],
        }
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @property
    def ids(self) -> set[str]:
        return {item.id for item in self.items}

    def to_dict(self) -> dict[str, Any]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "symbol": self.symbol,
            "cutoff": self.cutoff,
            "items": [item.to_dict() for item in self.items],
            "missing": list(self.missing),
            "data_quality": self.data_quality,
            "deterministic_card": self.deterministic_card,
            "market": self.market,
            "evidence_hash": self.evidence_hash,
        }


def build_evidence(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    symbol: str,
    *,
    max_news: int = MAX_NEWS,
    max_chars: int = MAX_EVIDENCE_CHARS,
) -> EvidencePack:
    payload = load_decision(conn, trade_date)
    if payload is None:
        raise EvidenceError(f"{trade_date} 没有决策仪表盘，先跑 decision 步")
    card = next((item for item in payload.get("cards") or [] if item.get("symbol") == symbol), None)
    if card is None:
        raise EvidenceError(f"{trade_date} 决策卡中没有 {symbol}")

    root = Path(data_dir)
    rules = DecisionSettings()
    bars = load_price_bars(root, symbol, trade_date)
    items: list[EvidenceItem] = []

    items.extend(_signal_items(conn, card, trade_date, symbol))
    items.extend(_price_items(bars, trade_date, symbol, rules))
    items.extend(_factor_items(conn, card, trade_date, symbol))
    items.extend(_status_items(conn, trade_date, symbol))
    items.extend(_event_items(card, trade_date, symbol))
    items.extend(_hit_items(card, trade_date, symbol))
    items.extend(_trader_items(conn, trade_date, symbol))
    items.extend(_limit_items(conn, trade_date, symbol))
    news_items = _news_items(card, trade_date, symbol)
    items.extend(news_items)
    items = _truncate(items, max_chars=max_chars, max_news=max_news)

    cutoff = datetime.combine(trade_date, time(15, 0), tzinfo=SHANGHAI).isoformat()
    market = ((payload.get("market") or {}).get("overview")) or {}
    return EvidencePack(
        trade_date=trade_date,
        symbol=symbol,
        cutoff=cutoff,
        items=items,
        missing=list(card.get("missing") or []),
        data_quality=payload.get("data_quality") or {},
        deterministic_card=card,
        market=market,
    )


def load_price_bars(root: Path, symbol: str, trade_date: date) -> pd.DataFrame | None:
    """读取决策所需两年分区（含 high），并按交易日截断。"""
    try:
        frames = []
        for year in (trade_date.year - 1, trade_date.year):
            path = root / "daily" / f"year={year}" / f"symbol={symbol}.parquet"
            if path.exists():
                frames.append(pd.read_parquet(path, columns=["date", "low", "high", "close"]))
    except Exception as exc:  # noqa: BLE001 - 单票读失败按缺数据处理
        logger.warning("日线 {} 读取失败：{}", symbol, exc)
        return None
    if not frames:
        return None
    bars = pd.concat(frames, ignore_index=True)
    days = pd.to_datetime(bars["date"], errors="coerce").dt.date
    window = bars.loc[days <= trade_date]
    if window.empty:
        return None
    return window.sort_values("date").reset_index(drop=True)


def _signal_items(
    conn: Connection,
    card: dict[str, Any],
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    row = _signal_row(conn, trade_date, symbol, card.get("strategy_id"))
    key = f"{symbol}@{trade_date.isoformat()}"
    values = {
        "rank": (card.get("rank"), f"策略排名 {card.get('rank')}"),
        "score": (card.get("score"), f"综合得分 {_fmt(card.get('score'), 4)}"),
        "weight": (card.get("weight"), f"权重 {_pct(card.get('weight'))}"),
        "entry": (
            (row or {}).get("entry_price"),
            f"信号入场价 {_fmt((row or {}).get('entry_price'))}",
        ),
    }
    return [
        EvidenceItem(
            id=f"ev:signal:{name}",
            kind="signal",
            table="strategy_signal",
            key=key,
            value=value,
            display=display,
        )
        for name, (value, display) in values.items()
    ]


def _price_items(
    bars: pd.DataFrame | None,
    trade_date: date,
    symbol: str,
    rules: DecisionSettings,
) -> list[EvidenceItem]:
    key = f"{symbol}@{trade_date.isoformat()}"
    if bars is None or bars.empty:
        return []
    closes = numeric_series(bars["close"]).dropna()
    if closes.empty:
        return []
    close = float(closes.iloc[-1])
    values: list[tuple[str, float | None, str]] = [
        ("close", close, f"收盘 {_fmt(close)}"),
    ]
    if len(closes) >= 2:
        prev = float(closes.iloc[-2])
        change = (close / prev - 1.0) * 100 if prev else None
        values.append(("pct_chg", change, f"当日涨跌幅 {_pct2(change)}"))
    if len(closes) >= rules.trend_short:
        ma20 = float(closes.tail(rules.trend_short).mean())
        values.append(("ma20", ma20, f"MA20 {_fmt(ma20)}"))
    if len(closes) >= rules.trend_long:
        ma60 = float(closes.tail(rules.trend_long).mean())
        values.append(("ma60", ma60, f"MA60 {_fmt(ma60)}"))
    if len(bars) >= rules.level_lookback and "low" in bars.columns:
        lows = numeric_series(bars["low"].tail(rules.level_lookback)).dropna()
        if not lows.empty:
            values.append(("low20", float(lows.min()), f"20日低点 {_fmt(float(lows.min()))}"))
        highs = numeric_series(bars["high"].tail(rules.level_lookback)).dropna()
        if not highs.empty:
            values.append(("high20", float(highs.max()), f"20日高点 {_fmt(float(highs.max()))}"))
    return [
        EvidenceItem(
            id=f"ev:price:{name}",
            kind="price",
            table="daily",
            key=key,
            value=value,
            display=display,
        )
        for name, value, display in values
        if value is not None
    ]


def _factor_items(
    conn: Connection,
    card: dict[str, Any],
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    percentiles = (card.get("evidence") or {}).get("factor_percentiles") or {}
    row = _signal_row(conn, trade_date, symbol, card.get("strategy_id")) or {}
    contributions = row.get("factor_contributions") or {}
    key = f"{symbol}@{trade_date.isoformat()}"
    items: list[EvidenceItem] = []
    for name, percentile in sorted(percentiles.items()):
        contribution = contributions.get(name)
        display = f"{name} 分位 {_fmt(percentile)}"
        if contribution is not None:
            display += f"，贡献 {_fmt(contribution, 4)}"
        items.append(
            EvidenceItem(
                id=f"ev:factor:{name}",
                kind="factor",
                table="factor_value",
                key=key,
                value=percentile,
                display=display,
            )
        )
    return items


def _status_items(
    conn: Connection,
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT is_st, tradestatus FROM stock_status WHERE trade_date = %s AND symbol = %s",
            (trade_date, symbol),
        )
        row = cur.fetchone()
    if row is None:
        return []
    is_st, tradestatus = row
    key = f"{symbol}@{trade_date.isoformat()}"
    trading = int(tradestatus if tradestatus is not None else 1)
    return [
        EvidenceItem(
            id="ev:status:is_st",
            kind="status",
            table="stock_status",
            key=f"{key}#is_st",
            value=int(is_st or 0),
            display=f"是否为 ST：{'是' if int(is_st or 0) else '否'}",
        ),
        EvidenceItem(
            id="ev:status:tradestatus",
            kind="status",
            table="stock_status",
            key=f"{key}#tradestatus",
            value=trading,
            display=f"交易状态：{'停牌' if trading == 0 else '正常'}",
        ),
    ]


def _event_items(
    card: dict[str, Any],
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    events = (card.get("evidence") or {}).get("events") or []
    items: list[EvidenceItem] = []
    for event in events:
        ex_date = str(event.get("ex_date") or "")
        event_type = str(event.get("event_type") or "")
        if not ex_date or not event_type:
            continue
        value = event.get("cash_per_share")
        if value is None:
            value = event.get("share_ratio")
        display_parts = [event_type, f"除权日 {ex_date}"]
        if event.get("cash_per_share") is not None:
            display_parts.append(f"每股现金 {_fmt(event['cash_per_share'], 4)}")
        if event.get("share_ratio") is not None:
            display_parts.append(f"每股送转 {_fmt(event['share_ratio'], 4)}")
        if event.get("source"):
            display_parts.append(f"源 {event['source']}")
        items.append(
            EvidenceItem(
                id=f"ev:event:{ex_date}#{event_type}",
                kind="event",
                table="corporate_event",
                key=f"{symbol}@{ex_date}#{event_type}",
                value=value,
                display="，".join(display_parts),
            )
        )
    return items


def _hit_items(
    card: dict[str, Any],
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    hit_stats = (card.get("evidence") or {}).get("hit_stats") or {}
    summary = hit_stats.get("hit_summary")
    if summary is None:
        return []
    return [
        EvidenceItem(
            id="ev:hit:summary",
            kind="hit",
            table="strategy_signal",
            key=f"{symbol}@{trade_date.isoformat()}#hit_summary",
            value=summary,
            display=f"同策略同窗口历史胜率 {json.dumps(summary, ensure_ascii=False)}",
        )
    ]


def _trader_items(
    conn: Connection,
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT " + LHB_NET_AMOUNT_SQL + " FROM top_traders "
            "WHERE trade_date = %s AND symbol = %s",
            (trade_date, symbol),
        )
        row = cur.fetchone()
    if row is None or row[0] is None:
        return []
    net = float(row[0])
    return [
        EvidenceItem(
            id="ev:lhb:net",
            kind="lhb",
            table="top_traders",
            key=f"{symbol}@{trade_date.isoformat()}#net_amount",
            value=net,
            display=f"龙虎榜净买额 {_fmt(net, 2)} 元",
        )
    ]


def _limit_items(
    conn: Connection,
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pool_type, consec_boards FROM limit_pool "
            "WHERE trade_date = %s AND symbol = %s ORDER BY pool_type",
            (trade_date, symbol),
        )
        rows = cur.fetchall()
    items: list[EvidenceItem] = []
    for pool_type, boards in rows:
        label = {"zt": "涨停", "zb": "炸板"}.get(str(pool_type), str(pool_type))
        items.append(
            EvidenceItem(
                id=f"ev:limit:{pool_type}",
                kind="limit",
                table="limit_pool",
                key=f"{symbol}@{trade_date.isoformat()}#{pool_type}",
                value=int(boards or 1),
                display=f"{label}，{int(boards or 1)} 连板",
            )
        )
    return items


def _news_items(
    card: dict[str, Any],
    trade_date: date,
    symbol: str,
) -> list[EvidenceItem]:
    news = (card.get("evidence") or {}).get("news") or []
    items: list[EvidenceItem] = []
    cutoff = datetime.combine(trade_date, time(15, 0), tzinfo=SHANGHAI)
    for item in news:
        news_id = item.get("news_id")
        if news_id is None:
            continue
        published = item.get("published_at")
        if not _before_cutoff(published, cutoff):
            continue
        display = f"{item.get('title') or ''}（{published or '时间未知'}）"
        if item.get("url"):
            display += f" {item['url']}"
        items.append(
            EvidenceItem(
                id=f"ev:news:{int(news_id)}",
                kind="news",
                table="news_item",
                key=f"news_id={int(news_id)}",
                value={
                    "title": item.get("title"),
                    "published_at": str(published) if published is not None else None,
                },
                display=display,
            )
        )
    return items


def _signal_row(
    conn: Connection,
    trade_date: date,
    symbol: str,
    strategy_id: Any,
) -> dict[str, Any] | None:
    clauses: list[LiteralString] = ["trade_date = %s", "symbol = %s"]
    params: list[Any] = [trade_date, symbol]
    if strategy_id is not None:
        clauses.append("strategy_id = %s")
        params.append(int(strategy_id))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT strategy_id, entry_price, factor_contributions
            FROM strategy_signal
            WHERE {" AND ".join(clauses)}
            ORDER BY strategy_id
            LIMIT 1
            """,
            params,
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "strategy_id": int(row[0]),
        "entry_price": _num(row[1]),
        "factor_contributions": row[2] if isinstance(row[2], dict) else {},
    }


def _before_cutoff(published: Any, cutoff: datetime) -> bool:
    if published is None:
        return True
    if isinstance(published, datetime):
        moment = published
    else:
        try:
            moment = datetime.fromisoformat(str(published))
        except ValueError:
            return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI)
    return moment <= cutoff


def _truncate(
    items: list[EvidenceItem],
    *,
    max_chars: int,
    max_news: int,
) -> list[EvidenceItem]:
    news = [item for item in items if item.kind == "news"]
    if len(news) > max_news:
        dropped = {item.id for item in news[max_news:]}
        items = [item for item in items if item.id not in dropped]
    news = [item for item in items if item.kind == "news"]
    factors = sorted(
        (item for item in items if item.kind == "factor"),
        key=lambda item: float(item.value or 0.0),
    )
    while _items_chars(items) > max_chars:
        if news:
            drop = news.pop()
            items = [item for item in items if item.id != drop.id]
            continue
        if factors:
            drop = factors.pop(0)
            items = [item for item in items if item.id != drop.id]
            continue
        break
    return items


def _items_chars(items: list[EvidenceItem]) -> int:
    return len(
        json.dumps(
            [item.to_dict() for item in items],
            ensure_ascii=False,
            default=str,
        )
    )


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(value: Any, digits: int = 2) -> str:
    number = _num(value)
    return "—" if number is None else f"{number:.{digits}f}"


def _pct(value: Any) -> str:
    number = _num(value)
    return "—" if number is None else f"{number * 100:.2f}%"


def _pct2(value: Any) -> str:
    number = _num(value)
    return "—" if number is None else f"{number:+.2f}%"
