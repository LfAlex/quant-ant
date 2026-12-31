import { describe, expect, it } from "vitest";
import { buildIntradayOption, buildIntradayPreviewOption } from "./intraday.js";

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

describe("悬停分时预览", () => {
  it("只保留价格线并画昨收参考线", () => {
    const option = buildIntradayPreviewOption(points, 9.9);
    expect(option.series).toHaveLength(1);
    expect(option.series[0].data).toEqual([10.0, 10.2, 10.1]);
    expect(option.series[0].markLine.data[0]).toMatchObject({ yAxis: 9.9 });
    expect(option.tooltip.show).toBe(false);
  });

  it("缺少昨收时不画参考线", () => {
    const option = buildIntradayPreviewOption(points, null);
    expect(option.series[0].markLine).toBeUndefined();
  });

  it("横轴只显示整点附近的少量刻度", () => {
    const long = Array.from({ length: 241 }, (_, index) => ({
      time: index === 0 ? "09:30" : index === 120 ? "13:01" : `t${index}`,
      close: 10,
    }));
    const formatter = buildIntradayPreviewOption(long, 9.9).xAxis.axisLabel.formatter;
    const labels = long.map((point) => formatter(point.time)).filter(Boolean);
    expect(labels).toEqual(["09:30"]);
  });
});
