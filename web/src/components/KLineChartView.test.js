import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import KLineChartView, {
  buildCandleTooltip, buildChipDistributionFigures, buildCostSegmentOverlays,
  buildPositionCostOverlay, buildTradeOverlays,
  buildTrainingBoundaryOverlays, chipColumnWidth, createTimeFormatter,
  formatAmountYi, formatSequenceTime, toSequentialChartData,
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

  it("overlay 渲染在图表上方且不拦截指针事件", () => {
    const withOverlay = renderToString(createElement(KLineChartView, {
      bars: [], loading: true, overlay: createElement("span", { id: "hover-card" }, "分时"),
    }));
    expect(withOverlay).toContain('id="hover-card"');
    expect(withOverlay).toMatch(/pointer-events:\s*none/);

    const without = renderToString(createElement(KLineChartView, { bars: [], loading: true }));
    expect(without).not.toContain('id="hover-card"');
  });
});

describe("成交额展示", () => {
  it("tooltip 以亿元展示成交额，不再展示手数成交量", () => {
    const rows = buildCandleTooltip({
      current: {
        open: 10, high: 12, low: 9, close: 11,
        volume: 432552, amount: 9033128096, pct_change: 10, change: 1,
      },
    });
    const amount = rows.find((row) => row.title === "成交额");

    expect(amount?.value).toBe("90.33亿");
    expect(rows.some((row) => row.title === "volume")).toBe(false);
  });

  it("成交额缺失或为 0 时不伪造金额", () => {
    expect(formatAmountYi(null)).toBe("--");
    expect(formatAmountYi(undefined)).toBe("--");
    expect(formatAmountYi("abc")).toBe("--");
    expect(formatAmountYi(0)).toBe("0.00亿");
  });

  it("兼容从 kLineData 中读取成交额", () => {
    const rows = buildCandleTooltip({
      current: { kLineData: { amount: 929777242144.2 }, close: 3606, pct_change: 0 },
    });
    expect(rows.find((row) => row.title === "成交额")?.value).toBe("9,297.77亿");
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

  it("筹码只在主图窗格内绘制，按窗格顶部偏移裁剪", () => {
    const figures = buildChipDistributionFigures(payload, { width: 100, height: 200, top: 50 }, {
      convertToPixel: (price) => (price === 10 ? 40 : 100),
    });
    expect(figures).toHaveLength(1);
    expect(figures[0].attrs.y).toBeGreaterThanOrEqual(50);
  });

  it("筹码列宽度随图表宽度变化，并限制在 96～180px", () => {
    expect(chipColumnWidth(600)).toBe(108);
    expect(chipColumnWidth(1200)).toBe(180); // 更宽时封顶
    expect(chipColumnWidth(400)).toBe(96);   // 更窄时保底
    expect(chipColumnWidth(undefined)).toBe(108);
    expect(chipColumnWidth(0)).toBe(108);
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

  it("卖出标记透传退出原因，供图上标注止损/止盈", () => {
    const overlays = buildTradeOverlays([
      { action: "sell", revealed_index: 60, price: 12.3, exitReason: "take_profit" },
    ], bars);
    expect(overlays[0].extendData).toEqual({
      action: "sell",
      exitReason: "take_profit",
    });
  });

  it("买入标记透传买入原因，供图上标注策略买入", () => {
    const overlays = buildTradeOverlays([
      { action: "buy", revealed_index: 60, price: 10.2, entryReason: "signal" },
    ], bars);
    expect(overlays[0].extendData).toEqual({
      action: "buy",
      entryReason: "signal",
    });
  });

  it("买入标记透传命中的信号名称", () => {
    const overlays = buildTradeOverlays([
      {
        action: "buy",
        revealed_index: 60,
        price: 10.2,
        entryReason: "signal",
        entryDetail: "板块强度 / 龙头排名",
      },
    ], bars);
    expect(overlays[0].extendData.entryDetail).toBe("板块强度 / 龙头排名");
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

  it("同一组买卖点在日 K → 周 K → 日 K 来回切换后下标稳定、不漂移", () => {
    const dayBars = Array.from({ length: 10 }, (_, index) => ({
      training_day_start: index, training_day_end: index, low: 9 + index, high: 12 + index,
    }));
    const weekBars = [
      { training_day_start: 0, training_day_end: 4, low: 9, high: 16 },
      { training_day_start: 5, training_day_end: 9, low: 14, high: 21 },
    ];
    const actions = [
      { action: "buy", execution_index: 2, revealed_index: 2, price: 10.5 },
      { action: "sell", execution_index: 7, revealed_index: 7, price: 18.5 },
    ];
    const dayIndexes = buildTradeOverlays(actions, dayBars).map((item) => item.points[0].dataIndex);
    const weekIndexes = buildTradeOverlays(actions, weekBars).map((item) => item.points[0].dataIndex);
    const backToDay = buildTradeOverlays(actions, dayBars).map((item) => item.points[0].dataIndex);
    expect(dayIndexes).toEqual([2, 7]);
    expect(weekIndexes).toEqual([0, 1]);
    expect(backToDay).toEqual(dayIndexes);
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

describe("持仓成本线", () => {
  it("空仓或无效成本时不生成覆盖层", () => {
    expect(buildPositionCostOverlay(null)).toBeNull();
    expect(buildPositionCostOverlay(undefined)).toBeNull();
    expect(buildPositionCostOverlay(0)).toBeNull();
    expect(buildPositionCostOverlay(-10)).toBeNull();
    expect(buildPositionCostOverlay("abc")).toBeNull();
  });

  it("有效成本生成水平线覆盖层并保留两位小数标签", () => {
    const overlay = buildPositionCostOverlay(12.3456);
    expect(overlay).not.toBeNull();
    expect(overlay.name).toBe("POSITION_COST_LINE");
    expect(overlay.groupId).toBe("position-cost-line");
    expect(overlay.points).toEqual([{ dataIndex: 0, value: 12.3456 }]);
    expect(overlay.extendData.label).toBe("持仓成本 12.35");
  });
});

describe("回放成本线", () => {
  const bars = [
    { training_index: 0, low: 9, high: 11 },
    { training_index: 1, low: 10, high: 12 },
    { training_index: 2, low: 11, high: 13 },
    { training_index: 3, low: 11, high: 13 },
  ];

  it("按买卖成交还原加权成本，含手续费", () => {
    const segments = buildCostSegmentOverlays([
      { action: "buy", revealed_index: 1, price: 10, quantity: 100, fees: { total: 5 } },
      { action: "buy", revealed_index: 2, price: 12, quantity: 100, fees: { commission: 3, transfer_fee: 1 } },
      { action: "sell", revealed_index: 3, price: 13, quantity: 200, fees: { total: 6 } },
    ], bars);
    expect(segments).toHaveLength(1);
    const [segment] = segments;
    expect(segment.name).toBe("POSITION_COST_SEGMENT");
    expect(segment.groupId).toBe("position-cost-line");
    expect(segment.points.map((point) => point.dataIndex)).toEqual([1, 3]);
    // (10*100+5 + 12*100+4) / 200 = 11.045
    expect(segment.points[0].value).toBeCloseTo(11.045, 3);
    expect(segment.extendData.label).toBe("成本 11.04");
    expect(segment.extendData.open).toBeUndefined();
  });

  it("未平仓时成本线延伸到最后一根 K 线", () => {
    const segments = buildCostSegmentOverlays([
      { action: "buy", revealed_index: 0, price: 10, quantity: 100 },
    ], bars);
    expect(segments).toHaveLength(1);
    expect(segments[0].points.map((point) => point.dataIndex)).toEqual([0, 3]);
    expect(segments[0].points[0].value).toBeCloseTo(10, 6);
    // 未平仓段带 open 标记，供图表在已有持仓成本线时去重。
    expect(segments[0].extendData.open).toBe(true);
  });

  it("卖出无对应买入、无成交或空数据时不生成", () => {
    expect(buildCostSegmentOverlays([], bars)).toEqual([]);
    expect(buildCostSegmentOverlays([
      { action: "sell", revealed_index: 2, price: 12, quantity: 100 },
    ], bars)).toEqual([]);
    expect(buildCostSegmentOverlays([
      { action: "buy", revealed_index: 1, price: 0, quantity: 0 },
    ], bars)).toEqual([]);
    expect(buildCostSegmentOverlays([
      { action: "buy", revealed_index: 1, price: 10, quantity: 100 },
    ], [])).toEqual([]);
  });

  it("分批卖出按均价冲减成本，全部卖出后才收口", () => {
    const segments = buildCostSegmentOverlays([
      { action: "buy", revealed_index: 0, price: 10, quantity: 200 },
      { action: "sell", revealed_index: 2, price: 12, quantity: 100 },
      { action: "sell", revealed_index: 3, price: 11, quantity: 100 },
      { action: "buy", revealed_index: 3, price: 9, quantity: 100 },
    ], bars);
    expect(segments).toHaveLength(2);
    expect(segments[0].points.map((point) => point.dataIndex)).toEqual([0, 3]);
    expect(segments[0].points[0].value).toBeCloseTo(10, 6);
    expect(segments[1].points.map((point) => point.dataIndex)).toEqual([3, 3]);
    expect(segments[1].points[0].value).toBeCloseTo(9, 6);
  });

  it("分钟 K 按 execution_minute_cursor 映射到所属交易日", () => {
    const minuteBars = [
      { minute_cursor: 100, training_day_start: 0, training_day_end: 0, low: 9, high: 11 },
      { minute_cursor: 102, training_day_start: 1, training_day_end: 1, low: 10, high: 12 },
      { minute_cursor: 104, training_day_start: 2, training_day_end: 2, low: 11, high: 13 },
    ];
    const segments = buildCostSegmentOverlays([
      { action: "buy", execution_index: 1, revealed_index: 1, execution_minute_cursor: 101, price: 10, quantity: 100 },
    ], minuteBars);
    expect(segments).toHaveLength(1);
    expect(segments[0].points.map((point) => point.dataIndex)).toEqual([1, 2]);
  });
});
