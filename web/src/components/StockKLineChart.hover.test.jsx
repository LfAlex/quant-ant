// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const captured = vi.hoisted(() => ({ props: null }));

vi.mock("./KLineChartView.jsx", () => ({
  default: (props) => {
    captured.props = props;
    return <div data-testid="chart">{props.overlay}</div>;
  },
}));

vi.mock("./EChart.jsx", () => ({
  default: () => <div data-testid="echart" />,
}));

const get = vi.hoisted(() => vi.fn());

vi.mock("../api.js", () => ({
  api: { get: (...args) => get(...args) },
  errorText: (error) => error?.message || String(error),
}));

const { default: StockKLineChart } = await import("./StockKLineChart.jsx");

const INTRADAY = {
  trade_date: "2026-12-04",
  previous_close: 9.9,
  period: "1",
  points: [
    { time: "09:30", close: 10, volume: 100, amount: 1000 },
    { time: "09:31", close: 10.1, volume: 100, amount: 1010 },
  ],
};

function mockApi(intraday = INTRADAY) {
  get.mockImplementation((path, params) => {
    if (String(path).endsWith("/intraday")) return Promise.resolve(intraday);
    return Promise.resolve({ bars: [] });
  });
}

function renderChart(props = {}) {
  render(
    <StockKLineChart
      symbol="600000.SH" period="day" adjust="qfq" realtime={false}
      hoverIntraday {...props}
    />,
  );
  return captured.props;
}

function intradayCall() {
  return get.mock.calls.find(([path]) => String(path).endsWith("/intraday"));
}

afterEach(() => {
  cleanup();
  get.mockReset();
});

describe("日 K 悬停展示当日分时", () => {
  it("按悬停日取分时并标注 1 分钟粒度", async () => {
    mockApi();
    const props = renderChart();

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" }, realX: 120 });
    });

    await screen.findByText("2026-12-04 分时");
    await waitFor(() => expect(intradayCall()).toBeDefined());
    expect(intradayCall()).toEqual([
      "/api/stocks/600000.SH/intraday",
      { date: "2026-12-04" },
    ]);
    expect(screen.getByText("1 分钟")).toBeTruthy();
    expect(screen.getByTestId("echart")).toBeTruthy();
  });

  it("数据只有 5 分钟粒度时标注 5 分钟", async () => {
    mockApi({ ...INTRADAY, period: "5" });
    const props = renderChart();

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" }, realX: 120 });
    });

    expect(await screen.findByText("5 分钟")).toBeTruthy();
  });

  it("该日无分钟数据时给出提示", async () => {
    mockApi({ points: [], period: null, previous_close: 9.9, trade_date: null });
    const props = renderChart();

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2020-01-02" }, realX: 60 });
    });

    expect(await screen.findByText("该日无分钟数据")).toBeTruthy();
  });

  it("同一交易日反复移动只请求一次", async () => {
    mockApi();
    const props = renderChart();

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" }, realX: 120 });
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" }, realX: 130 });
    });
    await waitFor(() => expect(screen.getByText("2026-12-04 分时")).toBeTruthy());
    await waitFor(() => expect(intradayCall()).toBeDefined());

    expect(get.mock.calls.filter(([path]) => String(path).endsWith("/intraday"))).toHaveLength(1);
  });

  it("鼠标移出图表后隐藏卡片", async () => {
    mockApi();
    const props = renderChart();

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" }, realX: 120 });
    });
    await screen.findByTestId("hover-intraday");

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" } });
    });
    await waitFor(() => expect(screen.queryByTestId("hover-intraday")).toBeNull());
  });

  it("非日 K 周期不请求分时", async () => {
    mockApi();
    const onCrosshairChange = vi.fn();
    const props = renderChart({ period: "week", onCrosshairChange });

    await act(async () => {
      props.onCrosshairChange({ kLineData: { date: "2026-12-04" }, realX: 120 });
    });

    expect(onCrosshairChange).toHaveBeenCalledTimes(1);
    expect(intradayCall()).toBeUndefined();
    expect(screen.queryByTestId("hover-intraday")).toBeNull();
  });
});
