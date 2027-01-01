"""Agent 只读工具集（票 65）。

- 每个工具声明 JSON 参数 schema、最大返回行数与耗时上限；
- 只允许 SELECT / Parquet 读取，禁止任何写 SQL；
- 统一返回 `{data, source_refs, truncated}`，供模型引用与前端展示。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Any, LiteralString, cast

import pandas as pd
from psycopg.connection import Connection

from quant.backtest.hit_tracking import hit_rate_summary
from quant.core.jsonutil import jsonable
from quant.data.calendar import latest_trade_date
from quant.data.news.base import SHANGHAI
from quant.data.news.store import load_news
from quant.factor.storage import load_factor_values
from quant.llm.store import load_analysis, load_claim_checks, load_outcome_checks
from quant.market_review import market_overview
from quant.reporting.decision import load_decision

MAX_ROWS = 40


@dataclass
class ToolContext:
    conn: Connection
    data_dir: Path


@dataclass
class ToolResult:
    data: Any
    source_refs: list[str] = field(default_factory=list)
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "data": jsonable(self.data),
            "source_refs": list(self.source_refs),
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class AgentTool:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[ToolContext, dict[str, Any]], ToolResult]
    max_rows: int = MAX_ROWS
    timeout_s: float = 5.0

    def spec(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }


TOOLS: dict[str, AgentTool] = {}


def tool(
    *,
    name: str,
    description: str,
    parameters: dict[str, Any],
    max_rows: int = MAX_ROWS,
    timeout_s: float = 5.0,
) -> Callable[[Callable[[ToolContext, dict[str, Any]], ToolResult]], AgentTool]:
    def register(handler: Callable[[ToolContext, dict[str, Any]], ToolResult]) -> AgentTool:
        TOOLS[name] = AgentTool(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            max_rows=max_rows,
            timeout_s=timeout_s,
        )
        return TOOLS[name]

    return register


def openai_tools() -> list[dict[str, Any]]:
    return [{"type": "function", "function": item.spec()} for item in TOOLS.values()]


def run_tool(
    name: str,
    ctx: ToolContext,
    args: dict[str, Any] | None = None,
) -> ToolResult:
    """执行白名单工具；调用方负责先判断 `name in TOOLS`。"""
    definition = TOOLS[name]
    started = time.monotonic()
    result = definition.handler(ctx, args or {})
    elapsed = time.monotonic() - started
    if elapsed > definition.timeout_s:
        result.truncated = True
        result.data = {
            "slow": True,
            "elapsed_ms": int(elapsed * 1000),
            "data": result.data,
        }
    return result


# ---- 工具实现 ----


@tool(
    name="get_signals",
    description="按交易日读取策略榜单（可限定策略），返回排名/分数/权重/入选原因。",
    parameters={
        "type": "object",
        "properties": {
            "date": {"type": "string", "description": "交易日 YYYY-MM-DD"},
            "strategy_id": {"type": "integer", "description": "可选，策略 id"},
        },
        "required": ["date"],
    },
)
def get_signals(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    trade_date = _as_date(args.get("date"))
    if trade_date is None:
        return ToolResult({"error": "date 缺失或不是 YYYY-MM-DD"}, [])
    clauses: list[LiteralString] = ["trade_date = %s"]
    params: list[Any] = [trade_date]
    if args.get("strategy_id") is not None:
        clauses.append("strategy_id = %s")
        params.append(int(args["strategy_id"]))
    params.append(MAX_ROWS + 1)
    with ctx.conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT strategy_id, symbol, score, weight, reason_codes, entry_price
            FROM strategy_signal
            WHERE {" AND ".join(clauses)}
            ORDER BY strategy_id, score DESC NULLS LAST, symbol
            LIMIT %s
            """,
            params,
        )
        rows = cur.fetchall()
    truncated = len(rows) > MAX_ROWS
    items: list[dict[str, Any]] = []
    rank_by_strategy: dict[int, int] = {}
    for row in rows[:MAX_ROWS]:
        strategy_id = int(row[0]) if row[0] is not None else None
        key = strategy_id or 0
        rank_by_strategy[key] = rank_by_strategy.get(key, 0) + 1
        items.append(
            {
                "strategy_id": strategy_id,
                "rank": rank_by_strategy[key],
                "symbol": str(row[1]),
                "score": _num(row[2]),
                "weight": _num(row[3]),
                "reason_codes": row[4] or [],
                "entry_price": _num(row[5]),
            }
        )
    return ToolResult(
        items,
        [f"strategy_signal@{trade_date.isoformat()}"],
        truncated,
    )


@tool(
    name="get_decision_card",
    description="读取某交易日某标的的确定性决策卡（趋势/价位/风险/证据）。",
    parameters={
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "date": {"type": "string", "description": "交易日 YYYY-MM-DD"},
        },
        "required": ["symbol", "date"],
    },
    max_rows=1,
)
def get_decision_card(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    symbol = str(args.get("symbol") or "")
    trade_date = _as_date(args.get("date"))
    if not symbol or trade_date is None:
        return ToolResult({"error": "symbol/date 缺失"}, [])
    payload = load_decision(ctx.conn, trade_date)
    if payload is None:
        return ToolResult(None, [f"decision@{trade_date.isoformat()}"])
    card = next(
        (item for item in payload.get("cards") or [] if item.get("symbol") == symbol),
        None,
    )
    return ToolResult(card, [f"decision@{trade_date.isoformat()}#{symbol}"])


@tool(
    name="get_factor",
    description="读取某标的某因子在某日的值与全市场分位。",
    parameters={
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "factor_id": {"type": "string", "description": "因子名或 id"},
            "date": {"type": "string", "description": "交易日 YYYY-MM-DD"},
        },
        "required": ["symbol", "factor_id", "date"],
    },
    max_rows=1,
)
def get_factor(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    symbol = str(args.get("symbol") or "")
    factor = str(args.get("factor_id") or "")
    trade_date = _as_date(args.get("date"))
    if not symbol or not factor or trade_date is None:
        return ToolResult({"error": "symbol/factor_id/date 缺失"}, [])
    frame = load_factor_values(ctx.data_dir, factor, start=trade_date, end=trade_date)
    ref = f"factor_value@{factor}@{trade_date.isoformat()}"
    if frame.empty:
        return ToolResult(None, [ref])
    frame.index = pd.Index(pd.DatetimeIndex(frame.index).to_series().dt.date)
    if trade_date not in frame.index:
        return ToolResult(None, [ref])
    series = frame.loc[trade_date].dropna()
    if symbol not in series.index:
        return ToolResult(None, [ref])
    percentile = round(float(series.rank(pct=True)[symbol]) * 100.0, 2)
    return ToolResult(
        {"factor": factor, "value": _num(series[symbol]), "percentile": percentile},
        [ref],
    )


@tool(
    name="get_factor_history",
    description="读取某标的某因子最近 N 个交易日的值序列。",
    parameters={
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "factor_id": {"type": "string"},
            "days": {"type": "integer", "minimum": 1, "maximum": 60},
            "end": {"type": "string", "description": "可选截止日 YYYY-MM-DD，默认最新"},
        },
        "required": ["symbol", "factor_id", "days"],
    },
)
def get_factor_history(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    symbol = str(args.get("symbol") or "")
    factor = str(args.get("factor_id") or "")
    days = max(1, min(int(args.get("days") or 5), 60))
    end = _as_date(args.get("end")) or latest_trade_date(ctx.conn)
    if not symbol or not factor:
        return ToolResult({"error": "symbol/factor_id 缺失"}, [])
    frame = load_factor_values(
        ctx.data_dir,
        factor,
        start=end - timedelta(days=days * 3),
        end=end,
    )
    ref = f"factor_value@{factor}@{end.isoformat()}"
    if frame.empty:
        return ToolResult([], [ref])
    frame.index = pd.Index(pd.DatetimeIndex(frame.index).to_series().dt.date)
    if symbol not in frame.columns:
        return ToolResult([], [ref])
    series = frame[symbol].dropna().tail(days)
    rows = [
        {"date": cast(date, day).isoformat(), "value": _num(value)} for day, value in series.items()
    ]
    return ToolResult(rows, [ref], len(series) < days)


@tool(
    name="get_news",
    description="读取某标的（含市场级）最近 N 天的新闻/公告标题与时间。",
    parameters={
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "days": {"type": "integer", "minimum": 1, "maximum": 30},
            "until": {"type": "string", "description": "可选截止日 YYYY-MM-DD，默认现在"},
        },
        "required": ["symbol", "days"],
    },
)
def get_news(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    symbol = str(args.get("symbol") or "")
    days = max(1, min(int(args.get("days") or 7), 30))
    until = _as_date(args.get("until"))
    until_ts = (
        datetime.combine(until, dt_time.max, tzinfo=SHANGHAI)
        if until is not None
        else datetime.now(SHANGHAI)
    )
    since_ts = until_ts - timedelta(days=days)
    items = load_news(
        ctx.conn,
        symbol=symbol or None,
        since=since_ts,
        until=until_ts,
        limit=MAX_ROWS,
    )
    refs = [f"news_item#{item['news_id']}" for item in items]
    trimmed = [
        {
            "news_id": item["news_id"],
            "title": item["title"],
            "published_at": item["published_at"],
            "source": item["source"],
            "url": item["url"],
        }
        for item in items
    ]
    return ToolResult(trimmed, refs, len(items) >= MAX_ROWS)


@tool(
    name="get_hit_stats",
    description="读取某策略最近 N 天的历史胜率汇总（按持有窗）。",
    parameters={
        "type": "object",
        "properties": {
            "strategy_id": {"type": "integer"},
            "days": {"type": "integer", "minimum": 1, "maximum": 365},
            "end": {"type": "string", "description": "可选截止日 YYYY-MM-DD"},
        },
        "required": ["strategy_id", "days"],
    },
)
def get_hit_stats(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    if args.get("strategy_id") is None:
        return ToolResult({"error": "缺少策略 ID"}, [])
    strategy_id = int(args["strategy_id"])
    days = max(1, min(int(args.get("days") or 30), 365))
    end = _as_date(args.get("end")) or latest_trade_date(ctx.conn)
    frame = hit_rate_summary(
        ctx.data_dir,
        strategy_id=strategy_id,
        start=end - timedelta(days=days),
        end=end,
    )
    rows = jsonable(frame.to_dict(orient="records")) if not frame.empty else []
    return ToolResult(
        rows,
        [f"hit_tracking@strategy={strategy_id}"],
        False,
    )


@tool(
    name="get_market_overview",
    description="读取某交易日的市场概览（宽度/涨跌停/情绪/指数）。",
    parameters={
        "type": "object",
        "properties": {"date": {"type": "string", "description": "交易日 YYYY-MM-DD"}},
        "required": ["date"],
    },
    max_rows=1,
)
def get_market_overview(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    trade_date = _as_date(args.get("date"))
    if trade_date is None:
        return ToolResult({"error": "date 缺失"}, [])
    return ToolResult(
        market_overview(ctx.conn, trade_date, ctx.data_dir),
        [f"market_overview@{trade_date.isoformat()}"],
    )


@tool(
    name="get_llm_analysis",
    description="读取某标的某交易日的 LLM 分析与回主键验证结果。",
    parameters={
        "type": "object",
        "properties": {
            "symbol": {"type": "string"},
            "date": {"type": "string", "description": "交易日 YYYY-MM-DD"},
        },
        "required": ["symbol", "date"],
    },
    max_rows=1,
)
def get_llm_analysis(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    symbol = str(args.get("symbol") or "")
    trade_date = _as_date(args.get("date"))
    if not symbol or trade_date is None:
        return ToolResult({"error": "symbol/date 缺失"}, [])
    row = load_analysis(ctx.conn, trade_date, symbol)
    ref = f"llm_analysis@{trade_date.isoformat()}#{symbol}"
    if row is None:
        return ToolResult(None, [ref])
    analysis_id = int(row["analysis_id"])
    row["checks"] = {
        "claims": load_claim_checks(ctx.conn, analysis_id),
        "outcomes": load_outcome_checks(ctx.conn, analysis_id),
    }
    return ToolResult(row, [ref])


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
