"""Daily paper comparison of published versions, isolated from live signal tables."""

from datetime import date, timedelta
from typing import Any

import pandas as pd
from psycopg.types.json import Jsonb

from quant.backtest.market_rules import resolve_rule
from quant.portfolio.paper import PaperSettings, PaperTarget, paper_cost_model, simulate_paper
from quant.strategy.engine import ConfigurableStrategy
from quant.strategy.store import get_strategy


def daily_arm(
    history: dict[date, list[dict]], bars: pd.DataFrame, config: Any, settings: PaperSettings
) -> dict:
    days = sorted(history)
    signals = {
        day: [PaperTarget(row["symbol"], row["weight"]) for row in rows]
        for day, rows in history.items()
    }
    result = simulate_paper(
        signals,
        bars,
        settings,
        calendar=days,
        exit_rules=config.exit_rules,
        top_n=config.selection.top_n,
    )
    latest = result.nav[-1]
    trades = [trade for trade in result.trades if trade["trade_date"] == days[-1]]
    nav = latest["nav"]
    samples = []
    if len(days) > 1 and not bars.empty:
        prices = bars.pivot(index="trade_date", columns="symbol", values="close")
        for row in history[days[-2]]:
            name = row["symbol"]
            if name not in prices or not set(days[-2:]).issubset(prices.index):
                continue
            previous, current = prices.loc[days[-2:], name].tolist()
            if current > 0 and previous > 0:
                samples.append((row["score"], current / previous - 1))
    scores = pd.Series([s for s, _ in samples], dtype=float).rank()
    changes = pd.Series([r for _, r in samples], dtype=float).rank()
    ic = None
    if len(samples) >= 3 and scores.nunique() > 1 and changes.nunique() > 1:
        ic = float(scores.corr(changes))
    return {
        "nav": nav,
        "return": nav / result.nav[-2]["nav"] - 1 if len(days) > 1 else None,
        "fees": sum(t["fee"] for t in trades),
        "turnover": sum(t["amount"] for t in trades) / nav,
        "exposure": latest["market_value"] / nav,
        "manual": 0,
        "ic": ic,
        "ic_n": len(samples),
    }


def _record(backend, ctx, baseline: int, candidate: int, meta: pd.DataFrame, start: date) -> bool:
    conn = backend.conn
    day = ctx.trade_date
    conn.execute("SELECT pg_advisory_xact_lock(%s::int,%s::int)", (baseline, candidate))
    rows = conn.execute(
        """SELECT trade_date,signals,costs,result FROM research_shadow_day
           WHERE baseline_id=%s AND candidate_id=%s ORDER BY trade_date""",
        (baseline, candidate),
    ).fetchall()
    if rows and rows[-1][0] >= day:
        return rows[-1][0] == day and rows[-1][3]["alert"]
    if rows:
        missing = conn.execute(
            "SELECT 1 FROM trade_calendar WHERE is_open AND cal_date>%s AND cal_date<%s LIMIT 1",
            (rows[-1][0], day),
        ).fetchone()
        if missing:
            raise ValueError("影子组合缺少中间交易日，请按日期顺序补跑")
    rule = resolve_rule(conn, board="sh_main", trade_date=day)
    signals = {}
    result = {}
    costs = {}
    for key, sid in (("baseline", baseline), ("candidate", candidate)):
        strategy = get_strategy(conn, sid)
        if not strategy or strategy.config.degraded:
            raise ValueError("策略不可用或降级")
        config = strategy.config
        panels = backend._load_panels(
            config, start, day, versions=strategy.lineage.get("factor_versions")
        )
        engine = ConfigurableStrategy(config, panels, meta)
        selected = engine.generate_signals(day)
        signals[key] = [
            {"symbol": item.symbol, "weight": float(item.weight), "score": float(item.score)}
            for item in selected
        ]
        history = {r[0]: r[1][key] for r in rows}
        history[day] = signals[key]
        names = sorted({item["symbol"] for items in history.values() for item in items})
        bars = backend.price_bars(names, min(history), day) if names else pd.DataFrame()
        if names and bars.empty:
            raise ValueError("影子组合行情缺失")
        if not bars.empty:
            bars = bars.copy()
            bars["trade_date"] = pd.to_datetime(bars["trade_date"]).dt.date
        settings = PaperSettings(
            initial_cash=float(config.backtest.initial_cash),
            fee=float(rule.commission_rate),
            stamp=float(rule.stamp_tax_rate),
            slippage=float(config.backtest.slippage),
        )
        costs[key] = {"cost_model": paper_cost_model(settings)}
        if rows and rows[0][2][key] != costs[key]:
            raise ValueError("成本模型已变更，禁止重写原影子窗口")
        result[key] = daily_arm(history, bars, config, settings)
    delta = result["candidate"]["return"] - result["baseline"]["return"] if rows else None
    result.update(delta=delta, alert=delta is not None and abs(delta) > 0.02)
    conn.execute(
        """INSERT INTO research_shadow_day
           (baseline_id,candidate_id,trade_date,signals,result,costs) VALUES (%s,%s,%s,%s,%s,%s)""",
        (baseline, candidate, day, Jsonb(signals), Jsonb(result), Jsonb(costs)),
    )
    return result["alert"]


def run_daily(backend, ctx) -> dict:
    conn = backend.conn
    pairs = conn.execute(
        """SELECT old.strategy_id,new.strategy_id FROM publish_record p
           JOIN strategy_config new ON new.strategy_id=p.strategy_id AND new.version=p.to_version
           JOIN strategy_config old ON old.name=new.name AND old.version=p.from_version
             AND old.owner_id IS NOT DISTINCT FROM new.owner_id
           WHERE p.status='published' AND p.mode IN ('normal','rebase') AND new.status='active'
             AND p.effective_from<=%s ORDER BY new.strategy_id""",
        (ctx.trade_date,),
    ).fetchall()
    if not pairs:
        return {"pairs": 0, "alerts": []}
    start = ctx.trade_date - timedelta(days=backend.settings.factor_lookback_days)
    meta = backend._build_meta(ctx.symbols, start, ctx.trade_date, ctx=ctx)
    alerts = []
    for baseline, candidate in pairs:
        try:
            with conn.transaction():
                if _record(backend, ctx, baseline, candidate, meta, start):
                    alerts.append({"candidate": candidate, "reason": "RETURN_DEVIATION"})
        except Exception as exc:
            alerts.append({"candidate": candidate, "reason": str(exc)})
    return {"pairs": len(pairs), "alerts": alerts}
