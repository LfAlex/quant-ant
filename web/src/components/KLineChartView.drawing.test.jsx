// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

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

const BARS = Array.from({ length: 120 }, (_, i) => ({
  timestamp: i + 1,
  seq: i + 1,
  open: 10 + i * 0.01, high: 10.2 + i * 0.01, low: 9.8 + i * 0.01, close: 10.1 + i * 0.01,
  volume: 1000,
  ma: { 5: 10, 10: 10, 20: 10, 60: 10 },
}));

const wait = (ms) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });

async function renderChart(props = {}) {
  const view = render(
    <KLineChartView
      bars={BARS}
      dataVersion="drawing-test"
      indicators={{ ma: true }}
      enableDrawing
      drawingScope="600000.SH|day"
      {...props}
    />,
  );
  await wait(600);
  return view;
}

async function openDrawingMenu(user) {
  await user.click(screen.getByRole("button", { name: /画图/ }));
  return screen.findByText("趋势线（2 点）");
}

describe("K 线画图", () => {
  it("画图菜单列出趋势、通道、斐波那契等全部内置辅助线", async () => {
    await renderChart();
    const user = userEvent.setup();
    await openDrawingMenu(user);

    for (const label of [
      "趋势线（2 点）", "线段（2 点）", "射线（2 点）",
      "水平线（1 点）", "水平线段（2 点）", "水平射线（2 点）",
      "垂直线（1 点）", "垂直线段（2 点）", "垂直射线（2 点）",
      "平行通道（3 点）", "价格通道（3 点）", "价格线（1 点）",
      "斐波那契回调（黄金分割）（2 点）", "箭头标注（1 点）", "价格标签（1 点）",
    ]) {
      expect(screen.getByText(label)).toBeTruthy();
    }
  });

  it("点选趋势线后进入画线状态，完成后可撤销", async () => {
    await renderChart();
    const chart = holder.chart;
    const createSpy = vi.spyOn(chart, "createOverlay").mockReturnValue("overlay-1");
    const removeSpy = vi.spyOn(chart, "removeOverlay").mockImplementation(() => {});
    const user = userEvent.setup();

    await openDrawingMenu(user);
    await user.click(screen.getByText("趋势线（2 点）"));

    expect(createSpy).toHaveBeenCalledWith(
      expect.objectContaining({ name: "straightLine", onDrawEnd: expect.any(Function) }),
      "candle_pane",
    );
    expect(screen.getByText(/正在画：趋势线/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /撤销画线/ }).disabled).toBe(true);

    act(() => createSpy.mock.calls[0][0].onDrawEnd());
    expect(screen.queryByText(/正在画：趋势线/)).toBeNull();
    expect(screen.getByRole("button", { name: /撤销画线/ }).disabled).toBe(false);

    await user.click(screen.getByRole("button", { name: /撤销画线/ }));
    expect(removeSpy).toHaveBeenCalledWith({ id: "overlay-1" });
    expect(screen.getByRole("button", { name: /撤销画线/ }).disabled).toBe(true);
  });

  it("清除画线同时移除正在绘制的覆盖层", async () => {
    await renderChart();
    const chart = holder.chart;
    vi.spyOn(chart, "createOverlay").mockReturnValue("overlay-2");
    const removeSpy = vi.spyOn(chart, "removeOverlay").mockImplementation(() => {});
    const user = userEvent.setup();

    await openDrawingMenu(user);
    await user.click(screen.getByText("斐波那契回调（黄金分割）（2 点）"));
    expect(screen.getByText(/正在画：斐波那契回调/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /清除画线/ }));
    expect(removeSpy).toHaveBeenCalledWith({ id: "overlay-2" });
    expect(screen.queryByText(/正在画/)).toBeNull();
  });

  it("切换股票或周期后清空留存的画线", async () => {
    const { rerender } = await renderChart();
    const chart = holder.chart;
    const createSpy = vi.spyOn(chart, "createOverlay").mockReturnValue("overlay-3");
    const removeSpy = vi.spyOn(chart, "removeOverlay").mockImplementation(() => {});
    const user = userEvent.setup();

    await openDrawingMenu(user);
    await user.click(screen.getByText("水平线（1 点）"));
    act(() => createSpy.mock.calls[0][0].onDrawEnd());
    expect(screen.getByRole("button", { name: /清除画线/ }).disabled).toBe(false);

    rerender(
      <KLineChartView
        bars={BARS}
        dataVersion="drawing-test"
        indicators={{ ma: true }}
        enableDrawing
        drawingScope="000001.SZ|day"
      />,
    );
    expect(removeSpy).toHaveBeenCalledWith({ id: "overlay-3" });
    expect(screen.getByRole("button", { name: /清除画线/ }).disabled).toBe(true);
  });

  it("按 scope 恢复已保存的划线，scope 不匹配时不加载", async () => {
    const saved = [{
      name: "straightLine",
      points: [{ timestamp: 10, value: 10 }, { timestamp: 20, value: 11 }],
    }];
    const { rerender } = await renderChart({
      savedDrawings: saved,
      savedDrawingsScope: "other|day",
    });
    const chart = holder.chart;
    const createSpy = vi.spyOn(chart, "createOverlay");

    rerender(
      <KLineChartView
        bars={BARS}
        dataVersion="drawing-test"
        indicators={{ ma: true }}
        enableDrawing
        drawingScope="600000.SH|day"
        savedDrawings={saved}
        savedDrawingsScope="600000.SH|day"
      />,
    );
    await wait(200);

    expect(createSpy).toHaveBeenCalledWith(
      expect.objectContaining({ name: "straightLine", points: saved[0].points }),
      "candle_pane",
    );
    expect(screen.getByRole("button", { name: /撤销画线/ }).disabled).toBe(false);
  });

  it("画完后把当前 scope 的划线回传保存", async () => {
    const onDrawingsChange = vi.fn();
    await renderChart({ onDrawingsChange });
    const chart = holder.chart;
    vi.spyOn(chart, "createOverlay").mockReturnValue("overlay-9");
    vi.spyOn(chart, "getOverlayById").mockReturnValue({
      id: "overlay-9",
      name: "straightLine",
      points: [{ timestamp: 10, value: 10.1 }, { timestamp: 20, value: 10.4 }],
    });
    const user = userEvent.setup();

    await openDrawingMenu(user);
    await user.click(screen.getByText("趋势线（2 点）"));
    act(() => chart.createOverlay.mock.calls[0][0].onDrawEnd());
    await wait(450);

    expect(onDrawingsChange).toHaveBeenLastCalledWith([{
      name: "straightLine",
      points: [{ timestamp: 10, value: 10.1 }, { timestamp: 20, value: 10.4 }],
    }]);
  });
});
