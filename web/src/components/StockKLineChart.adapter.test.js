import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { beforeEach, describe, expect, it, vi } from "vitest";
import StockKLineChart from "./StockKLineChart.jsx";

const mocks = vi.hoisted(() => ({ hookArgs: null, hookResult: null, viewProps: null }));

vi.mock("./useStockKline.js", () => ({
  default: (args) => {
    mocks.hookArgs = args;
    return mocks.hookResult;
  },
  isMinutePeriod: (period) => ["1", "5", "10", "15", "30", "60"].includes(String(period)),
}));

vi.mock("./KLineChartView.jsx", () => ({
  default: (props) => {
    mocks.viewProps = props;
    return null;
  },
  buildCandleTooltip: () => [],
  macdBarStyles: () => ({}),
  volumeBarStyles: () => ({}),
}));

describe("StockKLineChart 数据适配", () => {
  beforeEach(() => {
    mocks.hookArgs = null;
    mocks.viewProps = null;
    mocks.hookResult = {
      payload: {
        bars: [{
          date: "2026-11-13", open: 10, high: 11, low: 9, close: 10.5,
          ma: { 5: 10.1, 10: 10.2 }, dif: 0.2, rsi: 66,
        }],
        indicator_meta: { source: "backend", cache: "hit" },
      },
      loading: false,
      error: null,
      realtimeStatus: "connected",
      loadVersion: 3,
      increment: {
        bar: { date: "2026-11-14", open: 10.5, high: 11.5, low: 10, close: 11 },
      },
    };
  });

  it("按成交日确定视窗，支持倒序明细并排除缺失的交易日", () => {
    mocks.hookResult.payload.bars = [
      { date: "2026-11-11" }, { date: "2026-11-12" }, { date: "2026-11-13" },
    ];
    renderToString(createElement(StockKLineChart, {
      symbol: "600000.SH", fitTradeRange: true,
      tradeMarkers: [
        { trade_date: "2026-11-13", side: "sell", price: 12 },
        { trade_date: "2026-11-12T09:30:00+08:00", side: "buy", price: 10 },
        { trade_date: "2026-11-10", side: "buy", price: 9 },
      ],
    }));
    const { markers, bars, tradeRange } = mocks.viewProps;
    expect(markers.map((m) => m.revealed_index)).toEqual([2, 1]);
    expect(tradeRange).toEqual({ first: bars[1].timestamp, last: bars[2].timestamp });
  });

  it("保持原请求参数，并向受控视图传递全量版本和单根实时增量", () => {
    const indicators = { ma: true, volume: true, macd: true };
    const onCrosshairChange = vi.fn();
    const chipDistribution = { as_of: "2026-11-13", points: [{ price: 10.5, weight_pct: 8 }] };
    renderToString(createElement(StockKLineChart, {
      symbol: "600000.SH", period: "week", adjust: "hfq",
      start: "2026-01-01", end: "2026-11-14", realtime: false, indicators, onCrosshairChange,
      chipDistribution,
    }));

    expect(mocks.hookArgs).toEqual({
      symbol: "600000.SH", period: "week", adjust: "hfq",
      start: "2026-01-01", end: "2026-11-14", realtime: false,
      maWindows: [5, 10, 20, 60],
    });
    expect(mocks.viewProps.maWindows).toEqual([5, 10, 20, 60]);
    expect(mocks.viewProps.indicators).toBe(indicators);
    expect(mocks.viewProps.dataVersion).toBe(3);
    expect(mocks.viewProps.bars).toHaveLength(1);
    expect(mocks.viewProps.bars[0]).toMatchObject({
      timestamp: new Date("2026-11-13T00:00:00+08:00").getTime(),
      ma5: 10.1, ma10: 10.2, dif: 0.2, rsi: 66,
    });
    expect(mocks.viewProps.increment).toMatchObject({
      timestamp: new Date("2026-11-14T00:00:00+08:00").getTime(), close: 11,
    });
    expect(mocks.viewProps.formatTime).toBeUndefined();
    expect(mocks.viewProps.formatTooltip).toBeUndefined();
    expect(mocks.viewProps.latestClose).toBe(10.5);
    expect(mocks.viewProps.onCollapsedChange).toEqual(expect.any(Function));
    expect(mocks.viewProps.onCrosshairChange).toBe(onCrosshairChange);
    expect(mocks.viewProps.chipDistribution).toBe(chipDistribution);
  });

  it("分钟周期使用 datetime、原始价格并关闭实时连接", () => {
    const minute = {
      datetime: "2026-11-13T09:31:00", open: 10, high: 11, low: 9, close: 10.5,
    };
    mocks.hookResult = {
      payload: { bars: [minute, { ...minute, datetime: "2026-11-13T09:32:00", close: 11 }], warning: "分钟数据已补数" },
      loading: false, error: null, realtimeStatus: "disabled", loadVersion: 1, increment: null,
    };

    const html = renderToString(createElement(StockKLineChart, {
      symbol: "600000.SH", period: "1", adjust: "qfq", realtime: true,
    }));

    expect(mocks.hookArgs).toMatchObject({ period: "1", adjust: "raw", realtime: false });
    expect(mocks.viewProps.bars[0].timestamp).toBe(new Date("2026-11-13T09:31:00+08:00").getTime());
    expect(mocks.viewProps.latestClose).toBe(11);
    expect(html).toContain("分钟数据已补数");
  });
});
