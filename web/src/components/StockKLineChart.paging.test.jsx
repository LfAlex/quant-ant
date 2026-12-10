// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const captured = vi.hoisted(() => ({ props: null }));

vi.mock("./KLineChartView.jsx", () => ({
  default: (props) => {
    captured.props = props;
    return <div data-testid="chart" />;
  },
}));

const get = vi.hoisted(() => vi.fn(() => Promise.resolve({ bars: [] })));

vi.mock("../api.js", () => ({
  api: { get: (...args) => get(...args) },
  errorText: (error) => error?.message || String(error),
}));

const { default: StockKLineChart, PAGE_SIZE, shiftDate } = await import("./StockKLineChart.jsx");

afterEach(() => {
  cleanup();
  get.mockClear();
});

function renderChart() {
  render(
    <StockKLineChart symbol="000001.SH" period="day" adjust="raw" realtime={false} />,
  );
  return captured.props;
}

/** 只取 loadData 发起的那次请求，忽略挂载时的初始加载。 */
function pagingCall() {
  return get.mock.calls.find(([, params]) => params?.end !== undefined);
}

describe("向左翻页加载更早的 K 线", () => {
  it("按边界日期往前取一页，窗口不重叠", async () => {
    const props = renderChart();
    get.mockResolvedValueOnce({
      bars: [
        { date: "2024-11-05", open: 1, high: 2, low: 1, close: 2, volume: 10 },
        { date: "2024-11-06", open: 2, high: 3, low: 2, close: 3, volume: 10 },
      ],
    });

    const page = await props.loadData({
      direction: "before",
      boundary: { date: "2024-11-06", timestamp: 1730822400000 },
    });

    const [, params] = pagingCall();
    expect(params.end).toBe("2024-11-05");
    expect(params.limit).toBe(PAGE_SIZE);
    expect(params.adjust).toBe("raw");
    // 与边界同一天的那根必须被滤掉，否则图表里会出现重复时间戳
    expect(page.bars.map((bar) => bar.date)).toEqual(["2024-11-05"]);
    expect(page.has_more_before).toBe(false);
  });

  it("满页时认为还有更早数据", async () => {
    const props = renderChart();
    const bars = Array.from({ length: PAGE_SIZE }, (_, index) => ({
      date: shiftDate("2024-12-31", -index - 1),
      open: 1, high: 2, low: 1, close: 2, volume: 10,
    }));
    get.mockResolvedValueOnce({ bars });

    const page = await props.loadData({
      direction: "before",
      boundary: { date: "2025-01-02", timestamp: 1735747200000 },
    });

    expect(page.has_more_before).toBe(true);
  });

  it("向后翻页不请求接口", async () => {
    const props = renderChart();
    const page = await props.loadData({ direction: "after", boundary: { date: "2026-11-26" } });

    expect(page).toEqual({ bars: [], has_more_before: false });
    expect(pagingCall()).toBeUndefined();
  });

  it("接口失败时返回空页，不清空已有数据", async () => {
    const props = renderChart();
    get.mockRejectedValueOnce(new Error("boom"));

    const page = await props.loadData({
      direction: "before",
      boundary: { date: "2024-11-06" },
    });

    expect(page).toEqual({ bars: [], has_more_before: false });
  });
});

describe("持仓成本线", () => {
  it("把持仓成本透传给图表并开启成本段", () => {
    render(
      <StockKLineChart
        symbol="000001.SH"
        period="day"
        adjust="qfq"
        realtime={false}
        positionCost={12.34}
        showTradeCost
      />,
    );
    expect(captured.props.positionCost).toBe(12.34);
    expect(captured.props.showCostSegments).toBe(true);
  });

  it("空仓时不传持仓成本", () => {
    render(
      <StockKLineChart symbol="000001.SH" period="day" adjust="qfq" realtime={false} />,
    );
    expect(captured.props.positionCost).toBeNull();
  });
});

describe("shiftDate", () => {
  it("跨月跨年都正确回退一天", () => {
    expect(shiftDate("2024-11-06", -1)).toBe("2024-11-05");
    expect(shiftDate("2026-01-01", -1)).toBe("2025-12-31");
    expect(shiftDate("2024-03-01", -1)).toBe("2024-02-29");
  });
});
