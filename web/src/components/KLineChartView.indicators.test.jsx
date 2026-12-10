// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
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

    const amountPane = chart.createIndicator.mock.calls.find(([, , options]) => options?.id === "volume");
    expect(amountPane?.[0]).toBe("BACKEND_AMOUNT");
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

describe("指标样式", () => {
  it("线条样式带 dashedValue，避免线段合并绘制时抛错", () => {
    render(<KLineChartView bars={BARS} dataVersion={1} indicators={{ ma: true }} />);
    const styles = chart.setStyles.mock.calls.at(-1)?.[0];
    expect(Array.isArray(styles?.indicator?.lines)).toBe(true);
    expect(styles.indicator.lines.length).toBeGreaterThan(0);
    for (const line of styles.indicator.lines) {
      expect(Array.isArray(line.dashedValue)).toBe(true);
    }
  });
});

describe("筹码独立列", () => {
  it("筹码绘制在图表右侧独立列，K 线窗格不再被右偏移挤压", () => {
    chart.getSize = vi.fn(() => ({ width: 600, height: 340, top: 0 }));
    chart.convertToPixel = vi.fn(() => ({ y: 120 }));
    try {
      const { rerender } = render(
        <KLineChartView
          bars={BARS}
          dataVersion={1}
          indicators={{}}
          chipDistribution={{ latest_close: 10, points: [{ price: 10, weight_pct: 10 }] }}
        />,
      );
      const column = screen.getByTestId("chip-column");
      expect(column.style.width).toBe("108px");
      // jsdom 无布局宽度，容器按 600 兜底；条形 y 来自主图价格轴换算
      expect(column.firstElementChild.style.top).toBe("117.875px");
      // 不再用右侧留白给筹码让位，K 线窗格可自由缩放、左右拖动
      expect(chart.setOffsetRightDistance).not.toHaveBeenCalled();

      // 缩放后价格轴映射变化，独立列按新坐标重算
      chart.convertToPixel.mockReturnValue({ y: 200 });
      const onZoom = chart.subscribeAction.mock.calls.find(([type]) => type === "onZoom")?.[1];
      act(() => onZoom({ scale: 0.8 }));
      expect(screen.getByTestId("chip-column").firstElementChild.style.top).toBe("197.875px");

      // 筹码消失后不再渲染独立列
      rerender(<KLineChartView bars={BARS} dataVersion={2} indicators={{}} chipDistribution={null} />);
      expect(screen.queryByTestId("chip-column")).toBeNull();
    } finally {
      delete chart.getSize;
      delete chart.convertToPixel;
    }
  });
});
