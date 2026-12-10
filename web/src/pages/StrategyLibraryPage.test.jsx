import { describe, expect, it } from "vitest";
import {
  filterLibraryEntries,
  formatBacktestSummary,
  libraryGradeLabel,
  libraryStatusText,
} from "./StrategyLibraryPage.jsx";

const entries = [
  {
    strategy_id: "S19",
    name: "均线趋势低吸",
    grade: "A",
    status: "supported",
    factor_names: ["s19_pullback_signal"],
    config_names: ["S19均线趋势低吸"],
    params: ["rps_s19"],
    data_deps: ["日线 OHLCV（前复权）"],
  },
  {
    strategy_id: "S01",
    name: "龙头战法",
    grade: "B",
    status: "degraded",
    factor_names: ["sector_strength"],
    config_names: ["龙头战法"],
    params: [],
    data_deps: ["日线 OHLCV（前复权）", "竞价额/撤单率/封单（缺失）"],
  },
  {
    strategy_id: "S31",
    name: "波浪理论",
    grade: "C",
    status: "not_supported",
    factor_names: [],
    config_names: [],
    params: [],
    data_deps: ["日线 OHLCV（前复权）"],
  },
];

describe("strategy library labels", () => {
  it("renders Chinese status and grade text", () => {
    expect(libraryStatusText("supported")).toBe("可用");
    expect(libraryStatusText("degraded")).toBe("降级");
    expect(libraryStatusText("not_supported")).toBe("未支持");
    expect(libraryStatusText(undefined)).toBe("-");
    expect(libraryGradeLabel("A")).toBe("A 级");
  });
});

describe("strategy library filtering", () => {
  it("returns all entries when no filter is given", () => {
    expect(filterLibraryEntries(entries)).toHaveLength(3);
    expect(filterLibraryEntries(undefined)).toEqual([]);
  });

  it("filters by grade and status", () => {
    expect(filterLibraryEntries(entries, { grade: "B" }).map((item) => item.strategy_id)).toEqual(["S01"]);
    expect(filterLibraryEntries(entries, { status: "supported" }).map((item) => item.strategy_id)).toEqual([
      "S19",
    ]);
  });

  it("searches id, factors, configs and params case-insensitively", () => {
    expect(filterLibraryEntries(entries, { query: "s19" }).map((item) => item.strategy_id)).toEqual(["S19"]);
    expect(filterLibraryEntries(entries, { query: "SECTOR_STRENGTH" }).map((item) => item.strategy_id)).toEqual([
      "S01",
    ]);
    expect(filterLibraryEntries(entries, { query: " 龙头 " }).map((item) => item.strategy_id)).toEqual(["S01"]);
    expect(filterLibraryEntries(entries, { query: "rps_s19" }).map((item) => item.strategy_id)).toEqual([
      "S19",
    ]);
  });

  it("combines grade, status and query filters", () => {
    expect(filterLibraryEntries(entries, { grade: "A", status: "degraded" })).toEqual([]);
    expect(
      filterLibraryEntries(entries, { status: "degraded", query: "竞价" }).map((item) => item.strategy_id)
    ).toEqual(["S01"]);
  });
});

describe("strategy library backtest summary", () => {
  it("formats an empty summary", () => {
    expect(formatBacktestSummary(null)).toBe("—");
    expect(formatBacktestSummary({ status: "done" })).toBe("—");
  });

  it("formats metrics and failure reasons", () => {
    expect(
      formatBacktestSummary({ total_return: 0.1234, max_drawdown: -0.0567, n_trades: 12, status: "done" })
    ).toBe("收益 12.34% · 回撤 -5.67% · 12 笔");
    expect(formatBacktestSummary({ status: "running" })).toBe("running");
    expect(formatBacktestSummary({ error: "数据缺失" })).toBe("失败：数据缺失");
  });
});
