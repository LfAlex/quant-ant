import { describe, expect, it } from "vitest";
import {
  buildSymbolStatsFromTrades,
  costReplayRequest,
  describeExitRules,
  filterBacktestRuns,
  formatExitReasons,
  formatMoney,
  num,
  pct,
  resolveSymbolStats,
} from "./BacktestPage.jsx";

const runs = [
  { run_id: 1, strategy_id: 60, strategy_name: "策略 A", status: "done" },
  { run_id: 2, strategy_id: 61, strategy_name: "策略 B", status: "running" },
  { run_id: 3, strategy_id: 60, strategy_name: "策略 A", status: "failed" },
];

describe("历史成本重跑", () => {
  const params = { cost_model: { version: "v1" }, fee: 1, slippage: 0.02, all_market: true };
  it("仅传来源编号，保留股票池且不覆盖旧成本", () => {
    const request = costReplayRequest({ ...runs[0], params });
    expect(request).toMatchObject({ strategy_id: 60, cost_source_run_id: 1, all_market: true, confirm: true });
    expect(request).not.toHaveProperty("fee");
    expect(request).not.toHaveProperty("slippage");
    for (const scope of [{ symbols: ["600000.SH"] }, { universe_index: "000300.SH" }]) {
      const scoped = costReplayRequest({ ...runs[0], params: { ...params, ...scope } });
      expect(scoped).toMatchObject(scope);
      expect(scoped).not.toHaveProperty("all_market");
    }
  });
  it("不为缺少快照、范围或未完成的记录创建请求", () => {
    expect(costReplayRequest(runs[0])).toBeNull();
    expect(costReplayRequest({ ...runs[0], params: { ...params, all_market: false } })).toBeNull();
    expect(costReplayRequest({ ...runs[1], params })).toBeNull();
  });
});

describe("filterBacktestRuns", () => {
  it("returns all runs when no filter is selected", () => {
    expect(filterBacktestRuns(runs)).toEqual(runs);
  });

  it("filters runs across strategies and statuses", () => {
    expect(filterBacktestRuns(runs, { strategyId: 60 }).map((run) => run.run_id)).toEqual([1, 3]);
    expect(filterBacktestRuns(runs, { status: "running" }).map((run) => run.run_id)).toEqual([2]);
  });

  it("supports combined filters and an empty result", () => {
    expect(filterBacktestRuns(runs, { strategyId: 60, status: "done" })).toEqual([runs[0]]);
    expect(filterBacktestRuns(runs, { strategyId: 61, status: "done" })).toEqual([]);
  });
});

describe("backtest metric formatting", () => {
  it("formats percentages and preserves zero", () => {
    expect(pct(-0.12345)).toBe("-12.35%");
    expect(pct(0)).toBe("0.00%");
  });

  it("shows placeholders for missing or invalid metrics", () => {
    expect(pct(null)).toBe("-");
    expect(pct("invalid")).toBe("-");
    expect(num(undefined)).toBe("-");
    expect(num(Number.NaN)).toBe("-");
  });

  it("formats decimal and integer values", () => {
    expect(num(-1.23456, 3)).toBe("-1.235");
    expect(num(0, 0)).toBe("0");
  });
});

describe("个股盈亏统计", () => {
  const trades = [
    { trade_date: "2024-01-02", symbol: "600000.SH", side: "buy", quantity: 100, price: 10, fee: 5 },
    { trade_date: "2024-01-10", symbol: "600000.SH", side: "sell", quantity: 100, price: 11, fee: 5 },
    { trade_date: "2024-01-03", symbol: "000001.SZ", side: "buy", quantity: 200, price: 5, fee: 5 },
    { trade_date: "2024-01-04", symbol: "000001.SZ", side: "sell", quantity: 200, price: 4.5, fee: 5 },
  ];

  it("旧报告从成交流水按 FIFO 汇总盈亏、胜率与持有天数", () => {
    const stats = buildSymbolStatsFromTrades(trades);
    expect(stats.map((item) => item.symbol)).toEqual(["600000.SH", "000001.SZ"]);
    expect(stats[0]).toMatchObject({
      trades: 2,
      buys: 1,
      sells: 1,
      realized_pnl: 95,
      win_rate: 1,
      open_quantity: 0,
      max_drawdown_pct: null,
    });
    expect(stats[0].return_pct).toBeCloseTo(0.095);
    expect(stats[0].avg_holding_days).toBe(8);
    expect(stats[1].realized_pnl).toBe(-105);
    expect(stats[1].win_rate).toBe(0);
    expect(stats[1].return_pct).toBeCloseTo(-0.105);
  });

  it("部分卖出按先进先出匹配成本", () => {
    const [stat] = buildSymbolStatsFromTrades([
      { trade_date: "2024-01-02", symbol: "600000.SH", side: "buy", quantity: 100, price: 10, fee: 0 },
      { trade_date: "2024-01-03", symbol: "600000.SH", side: "buy", quantity: 100, price: 12, fee: 0 },
      { trade_date: "2024-01-05", symbol: "600000.SH", side: "sell", quantity: 150, price: 11, fee: 0 },
    ]);
    expect(stat.realized_pnl).toBe(50);
    expect(stat.open_quantity).toBe(50);
  });

  it("优先使用后端 symbol_stats，缺失时回退到成交汇总", () => {
    const stored = [{ symbol: "000001.SZ", realized_pnl: 1 }];
    expect(resolveSymbolStats({ symbol_stats: stored, trades })).toBe(stored);
    expect(resolveSymbolStats({ trades })[0].symbol).toBe("600000.SH");
    expect(resolveSymbolStats({})).toEqual([]);
  });

  it("格式化金额并保留两位小数", () => {
    expect(formatMoney(1234.5)).toBe("1,234.50");
    expect(formatMoney(-12)).toBe("-12.00");
    expect(formatMoney(null)).toBe("-");
  });
});

describe("退出规则展示", () => {
  it("未配置退出规则时说明按调仓卖出", () => {
    expect(describeExitRules(null)).toBe("未启用（按调仓卖出）");
  });

  it("按配置项拼出规则摘要", () => {
    expect(
      describeExitRules({
        stop_loss: 0.08,
        take_profit_r: 2,
        max_holding_days: 10,
        cooldown_days: 3,
      })
    ).toBe("止损 8% · 止盈 2R · 最长持有 10 日 · 冷却 3 日");
  });

  it("退出原因按中文标签汇总，忽略零值", () => {
    expect(formatExitReasons({ stop_loss: 2, take_profit: 1, rebalance: 0 })).toBe(
      "止损 × 2 · 止盈 × 1"
    );
    expect(formatExitReasons({})).toBe("-");
  });

  it("票 86 新模式的摘要与原因标签", () => {
    expect(
      describeExitRules({
        stop_loss_mode: "ma_break",
        ma_break_window: 20,
        ma_break_confirm_days: 1,
        trailing_take_profit: "ratchet",
        exit_stack: ["ma_break", "climax_exit"],
        max_holding_days: 20,
        time_stop_requires_below_1r: true,
      })
    ).toBe(
      "跌破 MA20 1 日确认 · 1R 保本 / 2R 吊灯跟踪 · 分层仲裁：ma_break/climax_exit · 最长持有 20 日"
    );
    expect(
      formatExitReasons({ ma_break: 1, box_break: 1, climax_exit: 2, trailing_stop: 3 })
    ).toBe("跌破均线 × 1 · 跌破箱底 × 1 · 爆量滞涨止盈 × 2 · 跟踪止盈 × 3");
  });
});
