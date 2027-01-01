"""Read-only paired paper portfolios. Live and replay fills are not inputs."""

from collections.abc import Mapping
from datetime import date
from typing import Any

import pandas as pd
from psycopg import Connection
from psycopg.rows import dict_row

from quant.backtest.walk_forward import add_months
from quant.research_ai.publish import PublishError

REQUIRED = (
    "performance",
    "cost",
    "behavior",
    "freshness",
    "alerts",
    "dsr",
    "pbo",
    "lockbox",
    "human_approval",
    "kill_switch",
    "compliance",
    "real_tca",
)


def promotion(days: list[date], evidence: Mapping[str, bool]) -> dict[str, Any]:
    dates = sorted(set(days))
    process = len(dates) >= 20
    stage = bool(dates and add_months(dates[0], 3) <= dates[-1])
    blockers = [name for name in REQUIRED if evidence.get(name) is not True]
    return {
        "sessions": len(dates),
        "process_passed": process,
        "stage_passed": stage,
        "missing": blockers,
        "eligible": process and stage and not blockers,
    }


def portfolio(conn: Connection, strategy_id: int, owner: int | None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
        SELECT n.trade_date,n.nav,p.initial_cash,p.params,
               n.market_value / NULLIF(n.nav,0) AS exposure,
               t.amount / NULLIF(n.nav,0) AS turnover,t.fees,t.manual
        FROM paper_portfolio p JOIN strategy_config s USING(strategy_id)
        JOIN paper_portfolio_nav n USING(portfolio_id)
        CROSS JOIN LATERAL (
            SELECT COALESCE(sum(amount),0) AS amount,COALESCE(sum(fee),0) AS fees,
                   count(*) FILTER (WHERE reason='manual') AS manual
            FROM paper_portfolio_trade
            WHERE portfolio_id=p.portfolio_id AND trade_date=n.trade_date
        ) t
        WHERE p.strategy_id=%s AND (%s::integer IS NULL OR s.owner_id=%s)
        ORDER BY n.trade_date""",
            (strategy_id, owner, owner),
        )
        return cur.fetchall()


def daily_ic(conn: Connection, strategy_id: int, start: date, end: date) -> dict:
    """Rank correlation within the selected list, reported on the realization date."""
    rows = conn.execute(
        """WITH calendar AS (
               SELECT cal_date,lead(cal_date) OVER (ORDER BY cal_date) AS next_date
               FROM trade_calendar WHERE is_open AND cal_date BETWEEN %s AND %s
           ), sample AS (
               SELECT c.next_date AS day,s.score,(n.realized->>'next_return')::numeric AS ret
               FROM strategy_signal s JOIN next_day_confirm n USING(strategy_id,trade_date,symbol)
               JOIN calendar c ON s.trade_date=c.cal_date
               WHERE s.strategy_id=%s AND s.score IS NOT NULL
               AND n.realized->>'next_date'=to_char(c.next_date,'YYYY-MM-DD')
               AND jsonb_typeof(n.realized->'next_return')='number'
           ), ranks AS (
               SELECT day,
                   rank() OVER (PARTITION BY day ORDER BY score)
                       + (count(*) OVER (PARTITION BY day,score)-1)/2.0 AS sr,
                   rank() OVER (PARTITION BY day ORDER BY ret)
                       + (count(*) OVER (PARTITION BY day,ret)-1)/2.0 AS rr
               FROM sample
           ) SELECT day,count(*),CASE WHEN count(*)>=3 THEN corr(sr,rr) END
             FROM ranks GROUP BY day""",
        (start, end, strategy_id),
    )
    return {day: (n, ic) for day, n, ic in rows}


def attribute_deltas(daily: list[dict], aligned: bool) -> dict[str, int]:
    """Split the net gap into explicit fees and the residual including slippage."""
    buckets = {"above": 0, "below": 0, "within": 0, "unavailable": 0}
    for i, row in enumerate(daily):
        row.update(fee_contribution=None, before_fee_delta=None)
        if not aligned or not i or row.get("delta") is None:
            row.update(delta=None, alert=False)
            buckets["unavailable"] += 1
            continue
        delta = row["delta"]
        buckets["above" if delta > 0.02 else "below" if delta < -0.02 else "within"] += 1
        previous = daily[i - 1]
        if all(
            (previous[key].get("nav") or 0) > 0 and row[key].get("fees") is not None
            for key in ("baseline", "candidate")
        ):
            fees = (
                row["baseline"]["fees"] / previous["baseline"]["nav"]
                - row["candidate"]["fees"] / previous["candidate"]["nav"]
            )
            row.update(fee_contribution=fees, before_fee_delta=delta - fees)
    return buckets


def compare_paper(
    conn: Connection, baseline: int, candidate: int, owner: int | None
) -> dict[str, Any]:
    if baseline == candidate:
        raise PublishError("INVALID_VALUE", "两个策略版本必须不同")
    table = conn.execute("SELECT to_regclass('research_shadow_day')").fetchone()
    if table and table[0]:
        stored = conn.execute(
            """SELECT d.trade_date,d.result,d.costs FROM research_shadow_day d
            JOIN strategy_config b ON d.baseline_id=b.strategy_id
            JOIN strategy_config c ON d.candidate_id=c.strategy_id
            WHERE d.baseline_id=%s AND d.candidate_id=%s
              AND (%s::integer IS NULL OR (b.owner_id=%s AND c.owner_id=%s))
            ORDER BY d.trade_date""",
            (baseline, candidate, owner, owner, owner),
        ).fetchall()
        if stored:
            saved = [{"trade_date": row[0], **row[1]} for row in stored]
            calendar = [
                item[0]
                for item in conn.execute(
                    "SELECT cal_date FROM trade_calendar WHERE is_open "
                    "AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
                    (stored[0][0], stored[-1][0]),
                )
            ]
            aligned = calendar == [row[0] for row in stored]
            return {
                "source": "paper",
                "method": "published_shadow",
                "fill_feasibility": "unverified",
                "daily": saved,
                "buckets": attribute_deltas(saved, aligned),
                "aligned": aligned,
                "cost_parameters": [stored[-1][2][key] for key in ("baseline", "candidate")],
                "promotion": promotion(
                    calendar if aligned else [],
                    {"alerts": not any(item["alert"] for item in saved)},
                ),
            }
    arms = []
    for strategy_id in (baseline, candidate):
        rows = portfolio(conn, strategy_id, owner)
        if not rows:
            raise PublishError("BASELINE_NOT_FOUND", "缺少可用模拟组合")
        frame = pd.DataFrame(rows).set_index("trade_date")
        stats = daily_ic(conn, strategy_id, rows[0]["trade_date"], rows[-1]["trade_date"])
        frame["ic"] = [stats.get(day, (0, None))[1] for day in frame.index]
        frame["ic_n"] = [stats.get(day, (0, None))[0] for day in frame.index]
        nav = frame["nav"].astype(float)
        frame["return"] = nav.pct_change(fill_method=None)
        arms.append(frame)
    base, test = arms
    days = sorted(set(base.index) & set(test.index))
    if not days:
        raise PublishError("INVALID_VALUE", "两组没有共同的模拟日期")
    calendar = [
        row[0]
        for row in conn.execute(
            "SELECT cal_date FROM trade_calendar WHERE is_open "
            "AND cal_date BETWEEN %s AND %s ORDER BY cal_date",
            (days[0], days[-1]),
        )
    ]
    aligned = days == calendar and base.index.equals(test.index)
    daily = []
    for day in days:
        entry: dict[str, Any] = {"trade_date": day}
        for key, arm in (("baseline", base), ("candidate", test)):
            row = arm.loc[day]
            entry[key] = {
                field: float(row[field]) if pd.notna(row[field]) else None
                for field in (
                    "nav",
                    "turnover",
                    "fees",
                    "exposure",
                    "return",
                    "manual",
                    "ic",
                    "ic_n",
                )
            }
        delta = None
        if aligned and all(entry[arm]["return"] is not None for arm in ("baseline", "candidate")):
            delta = entry["candidate"]["return"] - entry["baseline"]["return"]
        entry.update(delta=delta, alert=delta is not None and abs(delta) > 0.02)
        daily.append(entry)
    return {
        "source": "paper",
        "method": "signal_replay",
        "fill_feasibility": "unverified",
        "daily": daily,
        "buckets": attribute_deltas(daily, aligned),
        "aligned": aligned,
        "cost_parameters": [arm.iloc[-1]["params"] for arm in arms],
        "promotion": promotion(
            days if aligned else [], {"alerts": not any(item["alert"] for item in daily)}
        ),
    }
