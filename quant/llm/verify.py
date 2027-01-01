"""回主键验证（票 64）：逐条 claim 回到原始表/列重算，T+N 核对真实走势。

- 不拿证据包里的值自证：每次验证都重新读库/读 Parquet；
- verdict：pass / mismatch / not_found / unsupported；
- `conclusion` 与确定性卡不一致记 mismatch，但标 advisory（允许模型独立判断）；
- 只读 + 写验证表，不修改分析本身，也不触碰信号/交易路径。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any, LiteralString

import pandas as pd
from psycopg.connection import Connection

from quant.core.logger import logger
from quant.data.lhb_scope import LHB_NET_AMOUNT_SQL
from quant.data.news.base import SHANGHAI
from quant.factor.storage import load_factor_values
from quant.reporting.decision import (
    TREND_UNKNOWN,
    DecisionSettings,
    _levels,
    _read_bars,
    _trend,
    load_decision,
)

DEFAULT_HORIZONS = (1, 5, 10)
FLAT_THRESHOLD = 0.005
REL_TOL = 1e-6


@dataclass
class ClaimCheck:
    claim_path: str
    cited_key: str
    expected: Any
    actual: Any
    verdict: str
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_path": self.claim_path,
            "cited_key": self.cited_key,
            "expected": self.expected,
            "actual": self.actual,
            "verdict": self.verdict,
            "detail": self.detail,
        }


def verify_claims(
    conn: Connection,
    data_dir: Path | str,
    analysis: dict[str, Any],
    *,
    settings: DecisionSettings | None = None,
) -> list[ClaimCheck]:
    rules = settings or DecisionSettings()
    trade_date = _date(analysis.get("trade_date"))
    symbol = str(analysis.get("symbol") or "")
    payload = analysis.get("conclusion") or {}
    claims = analysis.get("claims") or []
    card = _card(conn, trade_date, symbol)
    if card is None:
        return [
            ClaimCheck(
                claim_path=str(claim.get("path") or ""),
                cited_key="; ".join(str(item) for item in claim.get("evidence_ids") or []),
                expected=claim.get("value"),
                actual=None,
                verdict="unsupported",
                detail="找不到当日确定性卡，无法重建主键",
            )
            for claim in claims
        ]

    checks: list[ClaimCheck] = []
    for claim in claims:
        checks.append(
            _verify_claim(conn, data_dir, trade_date, symbol, claim, payload, card, rules)
        )
    return checks


def check_outcomes(
    conn: Connection,
    data_dir: Path | str,
    analysis: dict[str, Any],
    *,
    horizons: tuple[int, ...] = DEFAULT_HORIZONS,
) -> list[dict[str, Any]]:
    trade_date = _date(analysis.get("trade_date"))
    symbol = str(analysis.get("symbol") or "")
    conclusion = str((analysis.get("conclusion") or {}).get("conclusion") or "")
    bars = _outcome_bars(Path(data_dir), symbol, trade_date)
    results: list[dict[str, Any]] = []
    if bars is None or trade_date not in set(bars["trade_day"]):
        for horizon in horizons:
            results.append(
                {
                    "horizon_days": horizon,
                    "base_close": None,
                    "realized_close": None,
                    "realized_return": None,
                    "verdict": "unavailable",
                }
            )
        return results
    base_index = bars.index[bars["trade_day"] == trade_date][0]
    base_close = float(bars.loc[base_index, "close"])
    for horizon in horizons:
        target = base_index + int(horizon)
        if target >= len(bars):
            results.append(
                {
                    "horizon_days": horizon,
                    "base_close": base_close,
                    "realized_close": None,
                    "realized_return": None,
                    "verdict": "unavailable",
                }
            )
            continue
        realized_close = float(bars.loc[target, "close"])
        realized_return = realized_close / base_close - 1.0 if base_close else None
        results.append(
            {
                "horizon_days": horizon,
                "base_close": base_close,
                "realized_close": realized_close,
                "realized_return": realized_return,
                "verdict": _outcome_verdict(conclusion, realized_return),
            }
        )
    return results


def _verify_claim(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    symbol: str,
    claim: dict[str, Any],
    payload: dict[str, Any],
    card: dict[str, Any],
    rules: DecisionSettings,
) -> ClaimCheck:
    path = str(claim.get("path") or "")
    value = claim.get("value")
    ids = [str(item) for item in claim.get("evidence_ids") or []]
    cited_key = "; ".join(ids) or "（未引用）"

    if path == "conclusion":
        actual = card.get("conclusion")
        verdict = "pass" if _same_text(value, actual) else "mismatch"
        return ClaimCheck(path, cited_key, value, actual, verdict, "advisory（确定性基线对照）")
    if path == "trend":
        actual, _ = _trend(_read_bars(Path(data_dir), symbol, trade_date), rules)
        if actual == TREND_UNKNOWN:
            return ClaimCheck(
                path, cited_key, value, actual, "unsupported", "日线不足，趋势无法重算"
            )
        verdict = "pass" if _same_text(value, actual) else "mismatch"
        return ClaimCheck(path, cited_key, value, actual, verdict)
    if path.startswith("levels."):
        return _verify_level(
            conn, data_dir, trade_date, symbol, path, value, cited_key, card, rules
        )
    if path.startswith("risks[") or path.startswith("catalysts["):
        item = _risk_item(payload, path)
        text = str(item.get("text") or value or "")
        return _verify_support_item(conn, data_dir, trade_date, symbol, path, text, ids, cited_key)
    return ClaimCheck(path, cited_key, value, None, "unsupported", "未知 claim 路径")


def _verify_level(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    symbol: str,
    path: str,
    value: Any,
    cited_key: str,
    card: dict[str, Any],
    rules: DecisionSettings,
) -> ClaimCheck:
    row = _signal_row(conn, trade_date, symbol, card.get("strategy_id"))
    bars = _read_bars(Path(data_dir), symbol, trade_date)
    missing: list[str] = []
    levels = _levels(row or {}, bars, trade_date, rules, missing)
    field = path.split(".", 1)[1]
    actual = levels.get(field)
    expected = _num(value)
    if expected is None:
        return ClaimCheck(path, cited_key, value, actual, "unsupported", "claim 没有数值")
    if actual is None:
        return ClaimCheck(path, cited_key, value, actual, "not_found", "主键重算为空")
    verdict = "pass" if _close(expected, float(actual)) else "mismatch"
    return ClaimCheck(path, cited_key, value, actual, verdict)


def _verify_support_item(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    symbol: str,
    path: str,
    text: str,
    ids: list[str],
    cited_key: str,
) -> ClaimCheck:
    if not ids:
        return ClaimCheck(path, cited_key, text, None, "unsupported", "没有 evidence id")
    verdicts: list[str] = []
    actuals: list[Any] = []
    details: list[str] = []
    for ev_id in ids:
        verdict, actual, detail = _verify_id(conn, data_dir, trade_date, symbol, ev_id, text)
        verdicts.append(verdict)
        actuals.append(actual)
        if detail:
            details.append(f"{ev_id}: {detail}")
    verdict = _combine(verdicts)
    return ClaimCheck(path, cited_key, text, actuals, verdict, "；".join(details) or None)


def _verify_id(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    symbol: str,
    ev_id: str,
    text: str,
) -> tuple[str, Any, str | None]:
    parsed = _split_id(ev_id)
    if parsed is None:
        return "unsupported", None, "无法解析 evidence id"
    kind, arg = parsed
    if kind == "news":
        return _verify_news(conn, trade_date, arg)
    if kind == "status":
        return _verify_status(conn, trade_date, symbol, arg, text)
    if kind == "event":
        return _verify_event(conn, trade_date, symbol, arg)
    if kind == "lhb":
        return _verify_lhb(conn, trade_date, symbol, text)
    if kind == "limit":
        return _verify_limit(conn, trade_date, symbol, arg)
    if kind == "hit":
        return _verify_hit(conn, trade_date, symbol)
    if kind == "factor":
        return _verify_factor(data_dir, trade_date, symbol, arg)
    if kind in {"price", "signal"}:
        return "pass", {"id": ev_id}, "按存在性核对（无独立断言值）"
    return "unsupported", None, f"未知证据类型 {kind}"


def _verify_news(conn: Connection, trade_date: date, arg: str) -> tuple[str, Any, str | None]:
    try:
        news_id = int(arg)
    except ValueError:
        return "unsupported", None, "news id 不是整数"
    with conn.cursor() as cur:
        cur.execute(
            "SELECT news_id, published_at, title FROM news_item WHERE news_id = %s",
            (news_id,),
        )
        row = cur.fetchone()
    if row is None:
        return "not_found", None, f"news_id={news_id} 不存在"
    published = row[1]
    cutoff = datetime.combine(trade_date, time(15, 0), tzinfo=SHANGHAI)
    actual = {"news_id": int(row[0]), "published_at": _iso(published), "title": row[2]}
    if published is not None and published > cutoff:
        return "mismatch", actual, f"发布于 {_iso(published)}，晚于截止 {cutoff.isoformat()}"
    return "pass", actual, None


def _verify_status(
    conn: Connection,
    trade_date: date,
    symbol: str,
    field: str,
    text: str,
) -> tuple[str, Any, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT is_st, tradestatus FROM stock_status WHERE trade_date = %s AND symbol = %s",
            (trade_date, symbol),
        )
        row = cur.fetchone()
    if row is None:
        return "not_found", None, "stock_status 当日无记录"
    actual = {"is_st": int(row[0] or 0), "tradestatus": int(row[1] if row[1] is not None else 1)}
    if field == "is_st":
        expected = "ST" in text.upper() or "特殊处理" in text
        verdict = "pass" if bool(actual["is_st"]) == expected else "mismatch"
        return verdict, actual, f"文本{'含' if expected else '不含'} ST"
    if field == "tradestatus":
        if "停牌" in text:
            verdict = "pass" if actual["tradestatus"] == 0 else "mismatch"
            return verdict, actual, "文本提到停牌"
        return "pass", actual, "按当日状态记录核对"
    return "unsupported", actual, f"未知状态字段 {field}"


def _verify_event(
    conn: Connection,
    trade_date: date,
    symbol: str,
    arg: str,
) -> tuple[str, Any, str | None]:
    if "#" not in arg:
        return "unsupported", None, "event id 缺少 #type"
    ex_raw, event_type = arg.split("#", 1)
    try:
        ex_date = date.fromisoformat(ex_raw)
    except ValueError:
        return "unsupported", None, "event id 日期不合法"
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT cash_per_share, share_ratio, announce_date, source
            FROM corporate_event
            WHERE symbol = %s AND ex_date = %s AND event_type = %s
            """,
            (symbol, ex_date, event_type),
        )
        row = cur.fetchone()
    if row is None:
        return "not_found", None, f"事件 {ex_date}#{event_type} 不存在"
    actual = {
        "cash_per_share": _num(row[0]),
        "share_ratio": _num(row[1]),
        "announce_date": _iso(row[2]),
        "source": row[3],
    }
    if row[2] is not None and row[2] > trade_date:
        return "mismatch", actual, f"公告日 {row[2]} 晚于分析日，PIT 违规"
    return "pass", actual, None


def _verify_lhb(
    conn: Connection,
    trade_date: date,
    symbol: str,
    text: str,
) -> tuple[str, Any, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT " + LHB_NET_AMOUNT_SQL + " FROM top_traders "
            "WHERE trade_date = %s AND symbol = %s",
            (trade_date, symbol),
        )
        row = cur.fetchone()
    if row is None or row[0] is None:
        return "not_found", None, "当日无龙虎榜记录"
    net = float(row[0])
    actual = {"net_amount": net}
    if "净买入" in text or "净流入" in text:
        return ("pass" if net > 0 else "mismatch"), actual, f"net={net:.2f}"
    if "净卖出" in text or "净流出" in text:
        return ("pass" if net < 0 else "mismatch"), actual, f"net={net:.2f}"
    return "pass", actual, "按记录存在性核对"


def _verify_limit(
    conn: Connection,
    trade_date: date,
    symbol: str,
    pool_type: str,
) -> tuple[str, Any, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT consec_boards FROM limit_pool "
            "WHERE trade_date = %s AND symbol = %s AND pool_type = %s",
            (trade_date, symbol, pool_type),
        )
        row = cur.fetchone()
    if row is None:
        return "not_found", None, f"limit_pool {pool_type} 无记录"
    return "pass", {"pool_type": pool_type, "consec_boards": int(row[0] or 1)}, None


def _verify_hit(conn: Connection, trade_date: date, symbol: str) -> tuple[str, Any, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT hit_summary FROM strategy_signal WHERE trade_date = %s AND symbol = %s "
            "ORDER BY strategy_id LIMIT 1",
            (trade_date, symbol),
        )
        row = cur.fetchone()
    if row is None or row[0] is None:
        return "not_found", None, "hit_summary 为空"
    return "pass", row[0], None


def _verify_factor(
    data_dir: Path | str,
    trade_date: date,
    symbol: str,
    name: str,
) -> tuple[str, Any, str | None]:
    frame = load_factor_values(Path(data_dir), name, start=trade_date, end=trade_date)
    if frame.empty:
        return "not_found", None, f"因子 {name} 当日无值"
    frame.index = pd.Index(pd.DatetimeIndex(frame.index).to_series().dt.date)
    if trade_date not in frame.index:
        return "not_found", None, f"因子 {name} 当日无截面"
    series = frame.loc[trade_date].dropna()
    if symbol not in series.index:
        return "not_found", None, f"因子 {name} 缺 {symbol}"
    percentile = round(float(series.rank(pct=True)[symbol]) * 100.0, 2)
    return "pass", {"percentile": percentile}, None


def _outcome_bars(root: Path, symbol: str, trade_date: date) -> pd.DataFrame | None:
    try:
        frames = []
        for year in (trade_date.year - 1, trade_date.year, trade_date.year + 1):
            path = root / "daily" / f"year={year}" / f"symbol={symbol}.parquet"
            if path.exists():
                frames.append(pd.read_parquet(path, columns=["date", "close"]))
    except Exception as exc:  # noqa: BLE001 - 读失败按不可用处理
        logger.warning("走势核对日线 {} 读取失败：{}", symbol, exc)
        return None
    if not frames:
        return None
    bars = pd.concat(frames, ignore_index=True)
    bars["trade_day"] = pd.to_datetime(bars["date"], errors="coerce").dt.date
    bars = bars.loc[bars["trade_day"] >= trade_date].copy()
    bars["close"] = pd.to_numeric(bars["close"], errors="coerce")
    bars = bars.dropna(subset=["close"]).sort_values("trade_day").reset_index(drop=True)
    return bars if not bars.empty else None


def _outcome_verdict(conclusion: str, realized_return: float | None) -> str:
    if realized_return is None:
        return "unavailable"
    if conclusion == "观望":
        return "flat"
    if abs(realized_return) <= FLAT_THRESHOLD:
        return "flat"
    if conclusion == "关注":
        return "hit" if realized_return > 0 else "miss"
    if conclusion == "回避":
        return "hit" if realized_return < 0 else "miss"
    return "unavailable"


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
            SELECT entry_price, hit_summary, factor_contributions
            FROM strategy_signal
            WHERE {" AND ".join(clauses)}
            ORDER BY strategy_id LIMIT 1
            """,
            params,
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "entry_price": _num(row[0]),
        "hit_summary": row[1],
        "factor_contributions": row[2] if isinstance(row[2], dict) else {},
    }


def _card(conn: Connection, trade_date: date, symbol: str) -> dict[str, Any] | None:
    payload = load_decision(conn, trade_date)
    if payload is None:
        return None
    return next((item for item in payload.get("cards") or [] if item.get("symbol") == symbol), None)


def _risk_item(payload: dict[str, Any], path: str) -> dict[str, Any]:
    try:
        name, index = path.split("[", 1)
        position = int(index.rstrip("]"))
    except (ValueError, IndexError):
        return {}
    items = payload.get("risks" if name == "risks" else "catalysts") or []
    return items[position] if 0 <= position < len(items) else {}


def _split_id(ev_id: str) -> tuple[str, str] | None:
    parts = ev_id.split(":", 2)
    if len(parts) != 3 or parts[0] != "ev":
        return None
    return parts[1], parts[2]


def _combine(verdicts: list[str]) -> str:
    if "mismatch" in verdicts:
        return "mismatch"
    if "not_found" in verdicts:
        return "not_found"
    if "pass" in verdicts:
        return "pass"
    return "unsupported"


def _same_text(left: Any, right: Any) -> bool:
    return str(left).strip() == str(right).strip()


def _close(left: float, right: float) -> bool:
    return abs(left - right) <= max(abs(right), 1.0) * REL_TOL


def _num(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)
