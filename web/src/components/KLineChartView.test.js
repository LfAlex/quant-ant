import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import KLineChartView, {
  buildChipDistributionFigures, buildTradeOverlays, buildTrainingBoundaryOverlays,
  createTimeFormatter, formatSequenceTime, toSequentialChartData,
} from "./KLineChartView.jsx";

describe("K 线状态", () => {
  it("空数据提示补数与日期范围，请求错误时不重复显示空态", () => {
    const empty = renderToString(createElement(KLineChartView, { bars: [], loading: false }));
    expect(empty).toContain("当前周期暂无 K 线数据，请先补数或调整日期范围");

    const failed = renderToString(createElement(KLineChartView, {
      bars: [], loading: false, error: "接口不可用",
    }));
    expect(failed).toContain("K 线加载失败：接口不可用");
    expect(failed).not.toContain("当前周期暂无 K 线数据");
  });
});

describe("K 线内嵌筹码分布", () => {
  const payload = {
    points: [{ price: 10, weight_pct: 20 }, { price: 12, weight_pct: 10 }],
  };
  const bounding = { width: 600, height: 300 };

  it("使用主图价格轴定位，缩放后筹码纵坐标同步变化", () => {
    const figures = buildChipDistributionFigures(payload, bounding, {
      convertToPixel: (price) => 300 - (price - 10) * 50,
    });
    const zoomed = buildChipDistributionFigures(payload, bounding, {
      convertToPixel: (price) => 300 - (price - 10) * 100,
    });

    expect(figures).toHaveLength(2);
    expect(figures[0].attrs.y + figures[0].attrs.height).toBe(300);
    expect(figures[1].attrs.y).toBeCloseTo(198.125);
    expect(zoomed[1].attrs.y).toBeCloseTo(98.125);
    expect(figures[1].attrs.x).toBe(figures[0].attrs.x);
    expect(figures[0].attrs.width).toBeGreaterThan(figures[1].attrs.width);
  });

  it("价格超出主图可见范围时不绘制筹码", () => {
    const figures = buildChipDistributionFigures(payload, bounding, {
      convertToPixel: (price) => price === 10 ? 150 : 400,
    });
    expect(figures).toHaveLength(1);
  });
});

describe("训练序号坐标", () => {
  it("直接使用 seq 作为等距坐标，不把真实日期编码进 timestamp", () => {
    const bar = {
      seq: 61, date: "2024-03-08", open: 10, high: 12, low: 9, close: 11,
    };
    const data = toSequentialChartData(bar);
    expect(data.timestamp).toBe(61);
    expect(data.timestamp).not.toBe(new Date("2024-03-08T00:00:00+08:00").getTime());
    expect(toSequentialChartData({ ...bar, seq: 62 }).timestamp).toBe(62);
  });

  it("X 轴和 tooltip 共用第 N 根格式化，并向自定义格式化器传递位置类型", () => {
    expect(formatSequenceTime(61)).toBe("第 61 根");
    const formatTime = vi.fn((timestamp) => `第 ${timestamp} 根`);
    const formatter = createTimeFormatter(formatTime);
    expect(formatter(null, 61, "YYYY-MM-DD HH:mm", 2)).toBe("第 61 根");
    expect(formatter(null, 61, "YYYY-MM-DD HH:mm", 0)).toBe("第 61 根");
    expect(formatTime).toHaveBeenNthCalledWith(1, 61, 2);
    expect(formatTime).toHaveBeenNthCalledWith(2, 61, 0);
  });
});

describe("交易标记", () => {
  const bars = [
    { seq: 60, timestamp: 60, open: 10, high: 12, low: 9, close: 11 },
    { seq: 61, timestamp: 61, open: 11, high: 13, low: 10, close: 12 },
    { seq: 62, timestamp: 62, open: 12, high: 14, low: 11, close: 13 },
  ];

  it("按 revealed_index + 1 找到可见窗口中的实际成交根", () => {
    const overlays = buildTradeOverlays([
      { action: "buy", revealed_index: 60, price: 11.2 },
      { action: "sell", revealed_index: 61, price: 12.3 },
    ], bars);
    expect(overlays).toHaveLength(2);
    expect(overlays[0].points).toEqual([{ dataIndex: 1, value: 11.2 }]);
    expect(overlays[0].extendData).toEqual({ action: "buy" });
    expect(overlays[1].points).toEqual([{ dataIndex: 2, value: 12.3 }]);
    expect(overlays[1].extendData).toEqual({ action: "sell" });
  });

  it("新收盘成交按 execution_index 定位，历史开盘成交仍按 revealed_index 定位", () => {
    const overlays = buildTradeOverlays([
      { action: "buy", execution_index: 59, revealed_index: 60, price_source: "close", price: 10.8 },
      { action: "sell", execution_index: 60, revealed_index: 61, price_source: "open", price: 12.3 },
    ], bars);
    expect(overlays.map((item) => item.points[0].dataIndex)).toEqual([0, 2]);
  });

  it("hold 不产生标记，尚未揭示的成交根也不产生标记", () => {
    expect(buildTradeOverlays([
      { action: "hold", revealed_index: 60, price: 11.2 },
      { action: "buy", revealed_index: 62, price: 13.2 },
    ], bars)).toEqual([]);
  });

  it("没有 seq 的普通图表按 revealed_index 直接定位", () => {
    const overlays = buildTradeOverlays(
      [{ action: "buy", revealed_index: 1, price: 10.5 }],
      [{ low: 9, high: 11 }, { low: 10, high: 12 }],
    );
    expect(overlays[0].points).toEqual([{ dataIndex: 1, value: 10.5 }]);
  });

  it("前置加载后按 training_index 定位，并保留被动卖出标记", () => {
    const contextual = [
      { cursor: 40, training_index: null, low: 8, high: 10, close: 9 },
      { cursor: 41, training_index: 60, low: 10, high: 12, close: 11 },
      { cursor: 42, training_index: 61, low: 11, high: 13, close: 12 },
    ];
    const overlays = buildTradeOverlays([
      { action: "sell", revealed_index: 61, price: 12.2, forced: true },
    ], contextual);
    expect(overlays[0].points).toEqual([{ dataIndex: 2, value: 12.2 }]);
    expect(overlays[0].extendData).toEqual({ action: "sell", forced: true });
  });

  it("分钟图优先按成交分钟游标定位，聚合周期成交在首根时标记到该周期", () => {
    const minuteBars = [
      { minute_cursor: 100, training_day_start: 0, training_day_end: 0, low: 9, high: 11 },
      { minute_cursor: 102, training_day_start: 1, training_day_end: 1, low: 10, high: 12 },
      { minute_cursor: 104, training_day_start: 2, training_day_end: 2, low: 11, high: 13 },
    ];
    const overlays = buildTradeOverlays([
      { action: "buy", execution_index: 1, revealed_index: 1, execution_minute_cursor: 101, price: 10.5 },
      { action: "sell", execution_index: 2, revealed_index: 2, execution_minute_cursor: 103, price: 11.5 },
    ], minuteBars);
    expect(overlays.map((item) => item.points[0].dataIndex)).toEqual([1, 2]);
  });

  it("同一根日 K 先买后卖合并为正 T", () => {
    const overlays = buildTradeOverlays([
      { action: "buy", revealed_index: 60, price: 11.2 },
      { action: "sell", revealed_index: 60, price: 12.3 },
    ], bars);
    expect(overlays).toHaveLength(1);
    expect(overlays[0].points).toEqual([{ dataIndex: 1, value: 12.3 }]);
    expect(overlays[0].extendData).toEqual({
      action: "t", tKind: "positive", actions: ["buy", "sell"],
    });
  });

  it("多周期视图按 execution_index 合并正 T，强平仍单独保留", () => {
    const weekly = [
      { training_day_start: null, training_day_end: null, low: 8, high: 10 },
      { training_day_start: 55, training_day_end: 64, low: 10, high: 13 },
      { training_day_start: 65, training_day_end: 67, low: 11, high: 14, is_partial: true },
    ];
    const overlays = buildTradeOverlays([
      { action: "buy", execution_index: 60, revealed_index: 64, price: 11.2 },
      { action: "sell", execution_index: 63, revealed_index: 67, price: 12.2 },
      { action: "sell", execution_index: 67, revealed_index: 67, price: 12.8, forced: true },
    ], weekly);
    expect(overlays.map((item) => item.points[0].dataIndex)).toEqual([1, 2]);
    expect(overlays[0].extendData.tKind).toBe("positive");
    expect(overlays[1].extendData.forced).toBe(true);
  });

  it("同一根周 K 先卖后买显示反 T，同向多笔不合并", () => {
    const weekly = [{ training_day_start: 55, training_day_end: 64, low: 10, high: 13 }];
    const reverse = buildTradeOverlays([
      { action: "sell", execution_index: 60, revealed_index: 60, price: 11.2 },
      { action: "buy", execution_index: 61, revealed_index: 61, price: 12.2 },
    ], weekly);
    expect(reverse).toHaveLength(1);
    expect(reverse[0].extendData).toEqual({
      action: "t", tKind: "reverse", actions: ["sell", "buy"],
    });
    const buys = buildTradeOverlays([
      { action: "buy", execution_index: 60, revealed_index: 60, price: 11.2 },
      { action: "buy", execution_index: 61, revealed_index: 61, price: 12.2 },
    ], weekly);
    expect(buys).toHaveLength(2);
    expect(buys.every((item) => item.extendData.action === "buy")).toBe(true);
  });
});

describe("训练模拟边界", () => {
  const bars = [
    { training_index: null, close: 9 },
    { training_index: 59, close: 10 },
    { training_index: 60, close: 11 },
    { training_index: 80, close: 12 },
  ];

  it("活跃训练只显示模拟开始，结束回溯增加实际结束虚线", () => {
    expect(buildTrainingBoundaryOverlays(bars, 60, "active").map((item) => item.extendData.kind)).toEqual(["start"]);
    const finished = buildTrainingBoundaryOverlays(bars, 80, "finished");
    expect(finished.map((item) => item.extendData.kind)).toEqual(["start", "end"]);
    expect(finished[0].points).toEqual([{ dataIndex: 1, value: 10 }]);
    expect(finished[1].points).toEqual([{ dataIndex: 3, value: 12 }]);
  });

  it("新版训练从第 1 个交易日绘制开始边界，旧版默认仍从第 60 日开始", () => {
    const version4Bars = [
      { training_index: null, close: 9 },
      { training_index: 0, close: 10 },
      { training_index: 1, close: 11 },
    ];
    const current = buildTrainingBoundaryOverlays(version4Bars, 0, "active", 1);
    expect(current[0].points).toEqual([{ dataIndex: 1, value: 10 }]);
    const legacy = buildTrainingBoundaryOverlays(bars, 60, "active");
    expect(legacy[0].points).toEqual([{ dataIndex: 1, value: 10 }]);
  });

  it("周月视图按包含目标交易日的周期 bar 绘制边界", () => {
    const ranged = [
      { training_day_start: 50, training_day_end: 59, close: 10 },
      { training_day_start: 60, training_day_end: 80, close: 12 },
    ];
    const overlays = buildTrainingBoundaryOverlays(ranged, 80, "finished");
    expect(overlays.map((item) => item.points[0].dataIndex)).toEqual([0, 1]);
  });
});
