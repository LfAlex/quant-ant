import { describe, expect, it } from "vitest";
import { buildIntradayOption } from "./intraday.js";

const points = [
  { time: "09:30", close: 10.0, volume: 1000, amount: 10000 },
  { time: "09:35", close: 10.2, volume: 2000, amount: 20400 },
  { time: "09:40", close: 10.1, volume: 1500, amount: 15150 },
];

describe("分时图成本线", () => {
  it("未传入持仓成本时不绘制成本线", () => {
    const option = buildIntradayOption(points, 9.9);
    const priceSeries = option.series.find((item) => item.name === "价格");
    const data = priceSeries.markLine?.data || [];
    expect(data.some((item) => String(item.label?.formatter || "").includes("成本"))).toBe(false);
  });

  it("传入持仓成本时与昨收线共存", () => {
    const option = buildIntradayOption(points, 9.9, 10.15);
    const priceSeries = option.series.find((item) => item.name === "价格");
    const data = priceSeries.markLine.data;
    expect(data).toHaveLength(2);
    expect(data[0]).toMatchObject({ yAxis: 9.9, label: { formatter: "昨收 / 0%" } });
    expect(data[1]).toMatchObject({ yAxis: 10.15, label: { formatter: "持仓成本 10.15" } });
    expect(data[1].lineStyle.color).toBe("#a16207");
  });

  it("成本线会参与价格轴范围计算，保证可见", () => {
    const option = buildIntradayOption(points, 9.9, 11.5);
    const yAxis = option.yAxis[0];
    const maxDeviation = Math.max(
      ...points.map((item) => Math.abs(item.close / 9.9 - 1)),
      Math.abs(11.5 / 9.9 - 1),
    );
    // 轴范围在最大偏差外再留 15% 余量，避免一字板价格线贴边。
    expect(yAxis.max).toBeCloseTo(9.9 * (1 + maxDeviation * 1.15));
  });
});
