import { describe, expect, it } from "vitest";
import { filterBacktestRuns, num, pct } from "./BacktestPage.jsx";

const runs = [
  { run_id: 1, strategy_id: 60, strategy_name: "策略 A", status: "done" },
  { run_id: 2, strategy_id: 61, strategy_name: "策略 B", status: "running" },
  { run_id: 3, strategy_id: 60, strategy_name: "策略 A", status: "failed" },
];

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
