"""研究输入和反馈。只给模型研究窗内的证据，选择窗与模拟结果留给审核。"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from math import isfinite
from typing import cast

import pandas as pd
from psycopg.rows import dict_row

from quant.factor.storage import factor_path
from quant.research_ai.protocol import resolve_rebalance
from quant.strategy.config import known_factor_names


def evaluate_windows(protocol, config, base, candidate_runner, baseline_runner, options):
    report = {}
    for key in ("select_window", "shadow_window"):
        if not protocol.get(key):
            break
        start, end = map(date.fromisoformat, protocol[key])
        candidate = candidate_runner(config, start, end, **options)
        reference = baseline_runner(base, start, end, **options)
        result = compare(candidate["metrics"], reference["metrics"])
        days = len(
            set(item["date"] for item in candidate["daily_returns"])
            & set(item["date"] for item in reference["daily_returns"])
        )
        result["sessions"] = days
        result["passed"] = bool(
            result["improved"]
            and days >= 20
            and not candidate.get("degraded")
            and not reference.get("degraded")
        )
        report[key] = result
        if not result["passed"]:
            break
    report["eligible"] = all(
        report.get(key, {}).get("passed") for key in ("select_window", "shadow_window")
    )
    return report


METRICS = (
    "total_return",
    "max_drawdown",
    "sharpe_ratio",
    "win_rate",
    "n_trades",
    "blocked",
    "n_signals",
)


def rows(conn, sql, params):
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def attribution(trades):
    groups = defaultdict(lambda: {"count": 0, "wins": 0, "pnl": 0.0})
    fees = 0.0
    for trade in trades:
        fees += float(trade.get("fee") or 0)
        if trade.get("pnl") is None:
            continue
        group = groups[trade.get("exit_reason") or "other"]
        pnl = float(trade["pnl"])
        group["count"] += 1
        group["wins"] += int(pnl > 0)
        group["pnl"] = round(group["pnl"] + pnl, 2)
    return {"fees": round(fees, 2), "realized_by_exit": dict(groups)}


def compare(candidate, baseline):
    delta = {}
    for key in METRICS:
        a, b = candidate.get(key), baseline.get(key)
        if all(isinstance(x, (int, float)) and isfinite(x) for x in [a, b]):
            delta[key] = round(a - b, 8)
    valid = all(key in delta for key in ("total_return", "max_drawdown", "sharpe_ratio"))
    if not valid or any(m.get("degraded") or not m.get("n_trades") for m in [candidate, baseline]):
        return {"delta": delta, "score": None, "improved": False}
    risk = abs(candidate["max_drawdown"]) - abs(baseline["max_drawdown"])
    score = delta["total_return"] - risk + 0.1 * delta["sharpe_ratio"]
    return {
        "delta": delta,
        "score": round(score, 8),
        "improved": score > 0 and risk <= 0 and delta["total_return"] > 0,
    }


def factor_snapshot(data_dir, names, day, symbols):
    """Read just one daily cross-section per registered input factor."""
    result = {}
    for name in names:
        if name not in known_factor_names():
            continue
        path = factor_path(data_dir, name, day)
        if not path.is_file():
            result[name] = {"available": False}
            continue
        frame = pd.read_parquet(path, columns=["symbol", "value"])
        series = frame.set_index("symbol")["value"]
        values = cast(pd.Series, pd.to_numeric(series, errors="coerce"))
        values = values.replace([float("inf"), float("-inf")], float("nan")).dropna()
        result[name] = {
            "count": len(values),
            "median": float(values.median()) if len(values) else None,
            "values": {key: float(value) for key, value in values.items() if key in symbols},
        }
    return result


def next_day(conn, strategy_id, cutoff, *, start=None):
    plan = rows(
        conn,
        """
        SELECT s.trade_date,s.symbol,s.score,s.weight,s.factor_contributions,
               (SELECT min(cal_date) FROM trade_calendar
                WHERE is_open AND cal_date>s.trade_date) AS target_date,
               coalesce(n.conditions,s.confirm_rules) AS conditions,s.reason_codes
        FROM strategy_signal s LEFT JOIN next_day_confirm n USING(strategy_id,trade_date,symbol)
        WHERE s.strategy_id=%s AND s.trade_date=(
          SELECT max(sig.trade_date) FROM strategy_signal sig
          JOIN trade_calendar d ON d.cal_date=sig.trade_date AND d.is_open
          WHERE sig.strategy_id=%s AND sig.trade_date>=%s
          AND sig.trade_date IN (%s, (SELECT max(cal_date) FROM trade_calendar
                                      WHERE is_open AND cal_date<%s)))
        ORDER BY s.score DESC NULLS LAST,s.symbol LIMIT 50
        """,
        (strategy_id, strategy_id, start or date.min, cutoff, cutoff),
    )
    feedback = rows(
        conn,
        """
        SELECT trade_date,symbol,realized,candidate_reason FROM next_day_confirm
        WHERE strategy_id=%s AND trade_date<%s AND trade_date>=%s AND realized IS NOT NULL
        AND EXISTS (
            SELECT 1 FROM trade_calendar d
            WHERE d.is_open AND d.cal_date>trade_date AND d.cal_date<=%s
              AND realized->>'next_date'=to_char(d.cal_date,'YYYY-MM-DD')
        )
        ORDER BY trade_date DESC,symbol LIMIT 100
        """,
        (strategy_id, cutoff, start or date.min, cutoff),
    )
    buckets = defaultdict(list)
    reasons = defaultdict(list)
    for item in feedback:
        value = item["realized"]
        ret = value.get("next_return")
        if isinstance(ret, (int, float)):
            buckets[str(value.get("passed"))].append(ret)
            for reason in item["candidate_reason"] or []:
                reasons[str(reason)].append(ret)
    for rank, item in enumerate(plan, 1):
        item["rank"] = rank
        item["action"] = "按条件确认" if item["conditions"] else "观察"
        if item["target_date"] is None:
            item["action"] = "待交易日历更新"
    return {
        "as_of": str(cutoff),
        "plan": plan,
        "by_reason": {
            reason: {"count": len(values), "mean": sum(values) / len(values)}
            for reason, values in sorted(reasons.items(), key=lambda pair: -len(pair[1]))[:8]
        },
        "outcomes": feedback[:10],
        "by_confirmation": {
            key: {
                "count": len(values),
                "mean": sum(values) / len(values),
                "win_rate": sum(v > 0 for v in values) / len(values),
            }
            for key, values in buckets.items()
        },
    }


def context(conn, campaign, snapshot, data_dir=None):
    start, end = campaign["protocol"]["research_window"]
    sid = campaign["base_strategy_id"]
    runs = rows(
        conn,
        """
        SELECT run_id,status,params->>'start' AS start,params->>'end' AS end,
               params->>'rebalance' AS rebalance,metrics
        FROM backtest_run WHERE strategy_id=%s
        AND params->>'start'>=%s AND params->>'end'<=%s
        AND params->>'end' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
        ORDER BY run_id DESC LIMIT 6
    """,
        (sid, start, end),
    )
    for run in runs:
        metrics = run["metrics"] or {}
        run["metrics"] = {key: metrics.get(key) for key in METRICS}
    day = conn.execute(
        "SELECT max(cal_date) FROM trade_calendar WHERE is_open AND cal_date<=%s", (end,)
    ).fetchone()[0]
    observations = next_day(conn, sid, date.fromisoformat(end), start=start)
    observations["plan"] = observations["plan"][:8]
    symbols = [r["symbol"] for r in observations["plan"]]
    if day and data_dir is not None:
        observations["factor_snapshot"] = factor_snapshot(
            data_dir, snapshot["factor_versions"], day, symbols
        )
    observations["fundamentals"] = rows(
        conn,
        """
        SELECT DISTINCT ON (s.symbol) s.symbol,s.board,s.list_date,
               f.report_period,f.avail_date,f.roe,f.yoy_profit,v.pe_ttm,v.pb
        FROM stock s LEFT JOIN financial_report f ON f.symbol=s.symbol AND f.avail_date<=%s
        LEFT JOIN daily_valuation v ON v.symbol=s.symbol AND v.trade_date=%s
        WHERE s.symbol=ANY(%s) AND s.list_date<=%s
        ORDER BY s.symbol,f.report_period DESC,f.avail_date DESC,f.id DESC
    """,
        (end, day, symbols, end),
    )
    history = rows(
        conn,
        """
        SELECT t.trial_id,t.action_type,t.status,t.error_code,a.request->'payload' AS proposal,
               m.metrics->'comparison' AS comparison,m.metrics->'attribution' AS attribution,
               m.metrics->'factor_review' AS factor_review,m.metrics->'baseline' AS baseline,
               m.metrics->'baseline_attribution' AS baseline_attribution,
               m.metrics->'total_return' AS total_return,m.metrics->'win_rate' AS win_rate,
               m.metrics->'sharpe_ratio' AS sharpe_ratio,m.metrics->'max_drawdown' AS max_drawdown
        FROM research_trial t LEFT JOIN research_metric m ON m.trial_id=t.trial_id
             AND m.window_name='research'
        LEFT JOIN LATERAL (SELECT request FROM research_action WHERE trial_id=t.trial_id
                           ORDER BY action_id LIMIT 1) a ON true
        WHERE t.campaign_id=%s ORDER BY t.trial_id DESC LIMIT 6
    """,
        (campaign["campaign_id"],),
    )
    memory = rows(
        conn,
        """SELECT claim,evidence FROM research_memory WHERE campaign_id=%s
        AND status='active' AND visible_as_of<=%s ORDER BY memory_id DESC LIMIT 5""",
        (campaign["campaign_id"], end),
    )
    return {
        "goal": campaign["goal"][:1000],
        "baseline": snapshot["config"],
        "factor_versions": snapshot["factor_versions"],
        "window": [start, end],
        "rebalance": resolve_rebalance(campaign["protocol"]),
        "runs": runs,
        "observations": observations,
        "history": history,
        "memory": memory,
    }
