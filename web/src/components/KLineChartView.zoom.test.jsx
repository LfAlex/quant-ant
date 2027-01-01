// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

// 包的 main 指向不可用的 CJS bundle，测试里按相对路径加载 ESM 构建。
const holder = vi.hoisted(() => ({ chart: null }));
vi.mock("klinecharts", async () => {
  const actual = await vi.importActual("../../node_modules/klinecharts/dist/index.esm.js");
  return {
    ...actual,
    init: (...args) => {
      const chart = actual.init(...args);
      holder.chart = chart;
      return chart;
    },
  };
});

const { default: KLineChartView } = await import("./KLineChartView.jsx");

const ctxProxy = new Proxy({}, {
  get(target, key) {
    if (key === "measureText") return () => ({ width: 20, actualBoundingBoxAscent: 8 });
    if (key === "createLinearGradient" || key === "createRadialGradient") {
      return () => ({ addColorStop() {} });
    }
    if (key === "createPattern") return () => ({});
    if (key === "getImageData") return () => ({ data: new Uint8ClampedArray(4) });
    if (key === "canvas") return { width: 900, height: 640 };
    if (key in target) return target[key];
    return () => {};
  },
  set(target, key, value) { target[key] = value; return true; },
});

beforeAll(() => {
  globalThis.ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  HTMLCanvasElement.prototype.getContext = () => ctxProxy;
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => 900 });
  Object.defineProperty(HTMLElement.prototype, "clientHeight", { configurable: true, get: () => 640 });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  holder.chart = null;
});

const ALL = Array.from({ length: 400 }, (_, i) => ({
  timestamp: i + 1,
  cursor: i,
  seq: i + 1,
  open: 10 + i * 0.01, high: 10.2 + i * 0.01, low: 9.8 + i * 0.01, close: 10.1 + i * 0.01,
  volume: 1000,
  ma: { 5: 10, 10: 10, 20: 10, 60: 10 },
}));
const SESSION_BARS = ALL.slice(340, 359);
const toChart = (bar) => ({ ...bar, timestamp: bar.cursor + 1 });

const wait = (ms) => act(async () => { await new Promise((r) => setTimeout(r, ms)); });
const midIndex = (chart) => {
  const { from, to } = chart.getVisibleRange();
  return Math.round((from + to) / 2);
};
// 分页前插会改变数据下标，用中心那根 K 线的时间戳判断视图是否漂移。
const midTimestamp = (chart) => {
  const list = chart.getDataList();
  const index = Math.max(0, Math.min(list.length - 1, midIndex(chart)));
  return list[index]?.timestamp;
};

function makeLoader() {
  return vi.fn(async ({ direction, cursor }) => {
    if (direction === "after") return { bars: [], has_more_before: false, has_more_after: false };
    const first = Math.max(0, cursor - 80);
    return {
      bars: ALL.slice(first, cursor).map(toChart),
      has_more_before: first > 0,
      has_more_after: false,
    };
  });
}

describe("训练图表缩放与历史分页", () => {
  it("缩放改变 barSpace 且锚定可视区中心，不把视图拉回最新处", async () => {
    // 静态数据 + 无分页：前插历史不会干扰可视区判断
    render(
      <KLineChartView
        bars={ALL.slice(0, 300).map(toChart)}
        dataVersion="s-day-1"
        indicators={{ ma: true, volume: true }}
      />,
    );
    await wait(800);
    const chart = holder.chart;
    expect(chart).toBeTruthy();

    // 翻到历史区域（最后一根是第 300 根，此处只看到第 100 根附近）
    act(() => { chart.scrollToDataIndex(100, 0); });
    await wait(300);
    const before = { space: chart.getBarSpace(), ts: midTimestamp(chart) };
    expect(before.space).toBeGreaterThan(0);

    act(() => { screen.getByText(/放\s*大/).click(); });
    await wait(400);
    const zoomedIn = { space: chart.getBarSpace(), ts: midTimestamp(chart) };
    expect(zoomedIn.space).toBeGreaterThan(before.space);
    // 旧实现锚定最后一根 K 线，中心会右移数十根；中心锚定应基本不动
    expect(Math.abs(zoomedIn.ts - before.ts)).toBeLessThanOrEqual(3);

    act(() => { screen.getByText(/缩\s*小/).click(); });
    await wait(400);
    expect(chart.getBarSpace()).toBeCloseTo(before.space, 5);
    expect(Math.abs(midTimestamp(chart) - before.ts)).toBeLessThanOrEqual(3);

    // 回到最新处连续放大，最后一根 K 线不能被挤出屏幕
    act(() => { chart.scrollToRealTime(0); });
    await wait(300);
    const last = chart.getDataList().length - 1;
    act(() => { screen.getByText(/放\s*大/).click(); });
    await wait(300);
    act(() => { screen.getByText(/放\s*大/).click(); });
    await wait(300);
    expect(chart.getVisibleRange().to).toBeGreaterThanOrEqual(last);
  });

  it("向左滚动到首根时继续加载历史", async () => {
    const loadData = makeLoader();
    render(
      <KLineChartView
        bars={SESSION_BARS.map(toChart)}
        dataVersion="s-day-2"
        indicators={{ ma: true }}
        loadData={loadData}
      />,
    );
    await wait(1200);
    const chart = holder.chart;
    const initial = chart.getDataList().length;

    act(() => { chart.scrollToDataIndex(0, 0); });
    await wait(1200);
    expect(chart.getDataList().length).toBeGreaterThan(initial);
    expect(loadData).toHaveBeenCalled();
  });
});

describe("只读回放铺开训练区间", () => {
  // 60 根训练前历史 + 300 根已揭示训练 K 线：默认缩放（barSpace 8）装不下整段
  const REPLAY_BARS = [
    ...ALL.slice(0, 60).map((bar) => ({ ...bar, training_index: null })),
    ...ALL.slice(60, 360).map((bar, i) => ({ ...bar, training_index: i })),
  ];

  it("全量载入后模拟开始与模拟结束同时落在视窗内", async () => {
    render(
      <KLineChartView
        bars={REPLAY_BARS}
        dataVersion="s-replay-1"
        indicators={{ ma: true }}
        training={{ currentIndex: 299, status: "finished", initialVisibleBars: 1 }}
        fitTrainingRange
      />,
    );
    await wait(1000);
    const chart = holder.chart;
    // 训练起点 = 数据下标 60（training_index 0），终点 = 359（training_index 299）
    const { from, to } = chart.getVisibleRange();
    expect(from).toBeLessThanOrEqual(60);
    expect(to).toBeGreaterThan(359);
    expect(chart.getBarSpace()).toBeLessThan(8);
  });

  it("活跃训练不带自适应时不铺开，仍停在最新 K 线", async () => {
    render(
      <KLineChartView
        bars={REPLAY_BARS}
        dataVersion="s-active-1"
        indicators={{ ma: true }}
        training={{ currentIndex: 0, status: "active", initialVisibleBars: 1 }}
      />,
    );
    await wait(1000);
    const chart = holder.chart;
    expect(chart.getVisibleRange().to).toBeGreaterThanOrEqual(chart.getDataList().length - 1);
  });
});

describe("模拟组合成交区间", () => {
  it("打开及重置时都显示早期买入与后续卖出", async () => {
    render(
      <KLineChartView
        bars={ALL}
        dataVersion="paper"
        tradeRange={{ first: ALL[22].timestamp, last: ALL[235].timestamp }}
        markers={[
          { action: "buy", revealed_index: 22, price: 10.22 },
          { action: "sell", revealed_index: 235, price: 12.35 },
        ]}
      />,
    );
    await wait(350);
    const chart = holder.chart;
    const visible = () => {
      const { from, to } = chart.getVisibleRange();
      expect(from).toBeLessThanOrEqual(22);
      expect(to).toBeGreaterThan(235);
    };
    visible();
    chart.setBarSpace(10);
    chart.scrollToRealTime(0);
    expect(chart.getVisibleRange().from).toBeGreaterThan(22);
    screen.getByText("重置缩放").click();
    await wait(100);
    visible();
  });
});
