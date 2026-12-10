import { describe, expect, it } from "vitest";
import { filterSymbols, tradeReasonLabel, tradeSignalDetail } from "./PortfolioPage.jsx";

const symbols = [
  { symbol: "A", status: "holding" },
  { symbol: "B", status: "closed" },
  { symbol: "C", status: "closed" },
];

describe("filterSymbols", () => {
  it("returns all participated symbols by default", () => {
    expect(filterSymbols(symbols)).toEqual(symbols);
    expect(filterSymbols(symbols, "all")).toEqual(symbols);
  });

  it("filters by holding status", () => {
    expect(filterSymbols(symbols, "holding").map((item) => item.symbol)).toEqual(["A"]);
    expect(filterSymbols(symbols, "closed").map((item) => item.symbol)).toEqual(["B", "C"]);
  });
});

describe("tradeReasonLabel", () => {
  it("labels buy reasons", () => {
    expect(tradeReasonLabel({ side: "buy", reason: "signal" })).toBe("策略信号买入");
    expect(tradeReasonLabel({ side: "buy", reason: "rebalance" })).toBe("调仓买入");
  });

  it("labels sell reasons and falls back to the raw code", () => {
    expect(tradeReasonLabel({ side: "sell", reason: "stop_loss" })).toBe("止损");
    expect(tradeReasonLabel({ side: "sell", reason: "take_profit" })).toBe("止盈");
    expect(tradeReasonLabel({ side: "sell", reason: "max_holding" })).toBe("持有到期");
    expect(tradeReasonLabel({ side: "sell", reason: "custom" })).toBe("custom");
  });

  it("treats a buy without a reason as a strategy buy", () => {
    expect(tradeReasonLabel({ side: "buy" })).toBe("策略信号买入");
    expect(tradeReasonLabel({ side: "sell" })).toBe("-");
  });
});

describe("tradeSignalDetail", () => {
  it("returns the hit signal names for strategy buys", () => {
    expect(
      tradeSignalDetail({
        side: "buy",
        reason: "signal",
        signal_reason: "板块强度 / 龙头排名",
      })
    ).toBe("板块强度 / 龙头排名");
  });

  it("returns null for rebalances, sells and buys without signal detail", () => {
    expect(tradeSignalDetail({ side: "buy", reason: "rebalance", signal_reason: "x" })).toBeNull();
    expect(tradeSignalDetail({ side: "sell", reason: "signal", signal_reason: "x" })).toBeNull();
    expect(tradeSignalDetail({ side: "buy", reason: "signal" })).toBeNull();
    expect(tradeSignalDetail(null)).toBeNull();
  });
});
