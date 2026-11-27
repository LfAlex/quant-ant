// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

const { chart, initMock } = vi.hoisted(() => {
  const chart = new Proxy(
    {},
    { get: (target, key) => (target[key] ??= vi.fn(() => chart)) },
  );
  return { chart, initMock: vi.fn(() => chart) };
});

vi.mock("klinecharts", () => ({
  init: initMock,
  dispose: vi.fn(),
  registerIndicator: vi.fn(),
  registerOverlay: vi.fn(),
}));

const { default: KLineChartView } = await import("./KLineChartView.jsx");

const BARS = [
  { timestamp: 1, open: 10, high: 11, low: 9, close: 10.5, volume: 100 },
  { timestamp: 2, open: 10.5, high: 12, low: 10, close: 11.5, volume: 120 },
];

beforeAll(() => {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("主图指标重建", () => {
  it("移除主图指标时始终带指标名，不清空整个蜡烛窗格", () => {
    render(
      <KLineChartView
        bars={BARS}
        dataVersion={1}
        indicators={{ ma: true, boll: false, volume: true, macd: true }}
      />,
    );

    const candleCalls = chart.removeIndicator.mock.calls.filter(([pane]) => pane === "candle_pane");
    expect(candleCalls.length).toBeGreaterThan(0);
    // 每个调用都必须带第二个参数（指标名）；只传 paneId 会把内置蜡烛主图一起删掉
    expect(candleCalls.every((call) => typeof call[1] === "string")).toBe(true);
    expect(candleCalls.map((call) => call[1])).toEqual(
      expect.arrayContaining(["BACKEND_MA", "BACKEND_BOLL"]),
    );
  });

  it("传入等值的新对象不触发指标重建", () => {
    const { rerender } = render(
      <KLineChartView bars={BARS} dataVersion={1} indicators={{ ma: true, volume: true }} />,
    );
    const created = chart.createIndicator.mock.calls.length;
    const removed = chart.removeIndicator.mock.calls.length;
    expect(created).toBeGreaterThan(0);

    // 模拟调用方每次渲染都传内联字面量：值相同就应视为无变化
    rerender(
      <KLineChartView bars={BARS} dataVersion={1} indicators={{ ma: true, volume: true }} />,
    );
    expect(chart.createIndicator.mock.calls.length).toBe(created);
    expect(chart.removeIndicator.mock.calls.length).toBe(removed);
  });

  it("指标真正变化时才重建", () => {
    const { rerender } = render(
      <KLineChartView bars={BARS} dataVersion={1} indicators={{ ma: true, volume: true }} />,
    );
    const created = chart.createIndicator.mock.calls.length;

    rerender(<KLineChartView bars={BARS} dataVersion={1} indicators={{ ma: true }} />);
    expect(chart.createIndicator.mock.calls.length).toBeGreaterThan(created);
  });
});
