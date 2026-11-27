import { describe, expect, it } from "vitest";
import { buildCandleTooltip, macdBarStyles, volumeBarStyles } from "./StockKLineChart.jsx";

function changeLegends(current) {
  return buildCandleTooltip({ current }).slice(-2);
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
