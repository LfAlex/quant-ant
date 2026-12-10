import { describe, expect, it } from "vitest";
import {
  backtestTradeMarkers, buildCandleTooltip, macdBarStyles, volumeBarStyles,
} from "./StockKLineChart.jsx";

function changeLegends(current, prev) {
  return buildCandleTooltip({ current, prev })
    .filter((row) => ["涨跌额", "涨跌幅"].includes(row.title));
}

describe("buildCandleTooltip", () => {
  it("shows backend change fields with positive sign and rise color", () => {
    expect(changeLegends({ change: 0.2, pct_change: 1.25 })).toEqual([
      { title: "涨跌额", value: { text: "+0.20", color: "#d9363e" } },
      { title: "涨跌幅", value: { text: "+1.25%", color: "#d9363e" } },
    ]);
  });

  it("shows negative change fields with fall color", () => {
    expect(changeLegends({ change: -0.2, pct_change: -1.25 })).toEqual([
      { title: "涨跌额", value: { text: "-0.20", color: "#159a75" } },
      { title: "涨跌幅", value: { text: "-1.25%", color: "#159a75" } },
    ]);
  });

  it("uses placeholders when change fields are unavailable", () => {
    expect(changeLegends({ change: null, pct_change: null })).toEqual([
      { title: "涨跌额", value: { text: "--", color: "#999" } },
      { title: "涨跌幅", value: { text: "--", color: "#999" } },
    ]);
  });

  it("falls back to the previous close when backend change fields are missing", () => {
    expect(changeLegends({ close: 11 }, { close: 10 })).toEqual([
      { title: "涨跌额", value: { text: "+1.00", color: "#d9363e" } },
      { title: "涨跌幅", value: { text: "+10.00%", color: "#d9363e" } },
    ]);
    expect(changeLegends({ close: 9 }, { close: 10 })).toEqual([
      { title: "涨跌额", value: { text: "-1.00", color: "#159a75" } },
      { title: "涨跌幅", value: { text: "-10.00%", color: "#159a75" } },
    ]);
    expect(changeLegends({ close: 10 }, null)).toEqual([
      { title: "涨跌额", value: { text: "--", color: "#999" } },
      { title: "涨跌幅", value: { text: "--", color: "#999" } },
    ]);
  });

  it("shows turnover rate as a percentage", () => {
    const rows = buildCandleTooltip({ current: { turnover_rate: 0.0156 } });
    expect(rows.find((row) => row.title === "换手率")).toEqual({
      title: "换手率", value: "1.56%",
    });
  });

  it.each([
    [12, "+20.00%", "#d9363e"],
    [8, "-20.00%", "#159a75"],
    [10, "0.00%", "#999"],
  ])("calculates change to latest close %s", (latestClose, text, color) => {
    const rows = buildCandleTooltip({
      current: { close: 10, change: 0, pct_change: 0 }, latestClose,
    });
    expect(rows.at(-1)).toEqual({ title: "至今涨跌幅", value: { text, color } });
  });

  it("uses a placeholder for an unavailable latest close", () => {
    const rows = buildCandleTooltip({
      current: { close: 10, change: null, pct_change: null }, latestClose: null,
    });
    expect(rows.at(-1)).toEqual({
      title: "至今涨跌幅", value: { text: "--", color: "#999" },
    });
  });
});

const indicator = { styles: { bars: [{ upColor: "#d9363e", downColor: "#159a75", noChangeColor: "#999" }] } };
const defaultStyles = { bars: [{ upColor: "default-up", downColor: "default-down", noChangeColor: "default-flat" }] };

describe("volumeBarStyles", () => {
  it.each([
    [11, 10, "#d9363e"],
    [9, 10, "#159a75"],
    [10, 10, "#999"],
  ])("colors close=%s against open=%s", (close, open, color) => {
    expect(volumeBarStyles({ current: { kLineData: { close, open } } }, indicator, defaultStyles)).toEqual({ color });
  });

  it("uses flat color when k-line data is missing", () => {
    expect(volumeBarStyles({ current: {} }, indicator, defaultStyles)).toEqual({ color: "#999" });
  });
});

describe("macdBarStyles", () => {
  it("colors positive histogram red and increasing bars hollow", () => {
    expect(macdBarStyles({ current: { indicatorData: { macd: 0.2 } }, prev: { indicatorData: { macd: 0.1 } } }, indicator, defaultStyles)).toEqual({
      style: "stroke", color: "#d9363e", borderColor: "#d9363e",
    });
  });

  it("colors negative histogram green and decreasing bars solid", () => {
    expect(macdBarStyles({ current: { indicatorData: { macd: -0.2 } }, prev: { indicatorData: { macd: -0.1 } } }, indicator, defaultStyles)).toEqual({
      style: "fill", color: "#159a75", borderColor: "#159a75",
    });
  });

  it("uses flat color for zero or missing histogram", () => {
    expect(macdBarStyles({ current: { indicatorData: { macd: 0 } } }, indicator, defaultStyles).color).toBe("#999");
    expect(macdBarStyles({ current: {} }, indicator, defaultStyles).color).toBe("#999");
  });

  it("uses the same first-bar fallback as the built-in MACD", () => {
    expect(macdBarStyles({ current: { indicatorData: { macd: 0.1 } } }, indicator, defaultStyles).style).toBe("stroke");
  });
});

describe("backtestTradeMarkers", () => {
  const bars = [
    { date: "2024-01-02", close: 10 },
    { date: "2024-01-03", close: 11 },
    { date: "2024-01-04", close: 12 },
  ];

  it("按交易日期对齐 K 线下标并转换买卖方向", () => {
    const markers = backtestTradeMarkers([
      { trade_date: "2024-01-02", side: "buy", price: 10, quantity: 100, fee: 5 },
      { trade_date: "2024-01-04", side: "sell", price: 12, quantity: 100, fee: 6 },
    ], bars);
    expect(markers).toEqual([
      { action: "buy", revealed_index: 0, price: 10, quantity: 100, fees: { total: 5 } },
      { action: "sell", revealed_index: 2, price: 12, quantity: 100, fees: { total: 6 } },
    ]);
  });

  it("区间外的成交不生成买卖点", () => {
    expect(backtestTradeMarkers([
      { trade_date: "2023-12-29", side: "buy", price: 9, quantity: 100, fee: 1 },
    ], bars)).toEqual([]);
    expect(backtestTradeMarkers([], bars)).toEqual([]);
  });

  it("卖出成交携带退出原因，买入不带", () => {
    const markers = backtestTradeMarkers([
      { trade_date: "2024-01-02", side: "buy", price: 10, quantity: 100, fee: 5 },
      { trade_date: "2024-01-04", side: "sell", price: 12, quantity: 100, fee: 6, exit_reason: "stop_loss" },
    ], bars);
    expect(markers[0]).not.toHaveProperty("exitReason");
    expect(markers[1].exitReason).toBe("stop_loss");
  });

  it("模拟组合成交把 reason 映射为买入/卖出原因", () => {
    const markers = backtestTradeMarkers([
      { trade_date: "2024-01-02", side: "buy", price: 10, quantity: 100, fee: 5, reason: "signal" },
      { trade_date: "2024-01-04", side: "sell", price: 12, quantity: 100, fee: 6, reason: "take_profit" },
    ], bars);
    expect(markers[0].entryReason).toBe("signal");
    expect(markers[0]).not.toHaveProperty("exitReason");
    expect(markers[1].exitReason).toBe("take_profit");
    expect(markers[1]).not.toHaveProperty("entryReason");
  });

  it("买入成交携带命中的信号名称", () => {
    const markers = backtestTradeMarkers([
      {
        trade_date: "2024-01-02",
        side: "buy",
        price: 10,
        quantity: 100,
        fee: 5,
        reason: "signal",
        signal_reason: "板块强度 / 龙头排名",
      },
      { trade_date: "2024-01-04", side: "sell", price: 12, quantity: 100, fee: 6, reason: "stop_loss" },
    ], bars);
    expect(markers[0].entryDetail).toBe("板块强度 / 龙头排名");
    expect(markers[1]).not.toHaveProperty("entryDetail");
  });
});
