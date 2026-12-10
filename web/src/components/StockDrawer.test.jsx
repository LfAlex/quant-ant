// @vitest-environment jsdom
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useContext, useEffect } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { api } from "../api.js";
import { StockDrawerContext } from "./stockDrawerContext.js";
import StockDrawerProvider, { STOCK_DRAWER_TABS } from "./StockKLineDrawer.jsx";
import StockLink from "./StockLink.jsx";

vi.mock("./StockLhbBoard.jsx", () => ({ default: () => <div data-testid="lhb-board" /> }));
const mockKlineChart = vi.hoisted(() => ({ props: null }));
vi.mock("./StockKLineChart.jsx", () => ({
  default: (props) => {
    mockKlineChart.props = props;
    return <div data-testid="kline-chart" />;
  },
}));
const mockEChart = vi.hoisted(() => ({ props: null }));
vi.mock("./EChart.jsx", () => ({
  default: (props) => {
    mockEChart.props = props;
    return <div data-testid="echart" />;
  },
}));
vi.mock("../api.js", () => ({
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), del: vi.fn() },
  errorText: (error) => error?.message || String(error),
}));

beforeAll(() => {
  window.matchMedia = window.matchMedia || ((query) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener() {},
    removeListener() {},
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() { return false; },
  }));
  window.ResizeObserver = window.ResizeObserver || class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

beforeEach(() => {
  mockKlineChart.props = null;
  mockEChart.props = null;
  api.get.mockResolvedValue({});
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("全站个股下钻抽屉", () => {
  it("提供日/周/月 K、当日分时与龙虎榜五个 Tab", () => {
    expect(STOCK_DRAWER_TABS.map((item) => item.key)).toEqual([
      "day", "week", "month", "intraday", "lhb",
    ]);
  });

  it("有全局 Provider 时点击个股名称打开抽屉，而不是直接离开当前页", () => {
    const openStockDrawer = vi.fn();
    render(
      <MemoryRouter>
        <StockDrawerContext.Provider value={{ openStockDrawer, closeStockDrawer: vi.fn() }}>
          <StockLink symbol="600000.SH" name="浦发银行" />
        </StockDrawerContext.Provider>
      </MemoryRouter>
    );
    fireEvent.click(screen.getByTitle(/查看 浦发银行/));
    expect(openStockDrawer).toHaveBeenCalledTimes(1);
    expect(openStockDrawer.mock.calls[0][0]).toMatchObject({
      symbol: "600000.SH",
      name: "浦发银行",
      initialTab: "day",
    });
    expect(screen.getByText("浦发银行").closest("a").getAttribute("href"))
      .toBe("/stocks/600000.SH");
  });

  it("龙虎榜入口可指定默认 Tab 与上榜日期", () => {
    const openStockDrawer = vi.fn();
    render(
      <MemoryRouter>
        <StockDrawerContext.Provider value={{ openStockDrawer, closeStockDrawer: vi.fn() }}>
          <StockLink
            symbol="301391.SZ"
            name="卡莱特"
            initialTab="lhb"
            lhbDate="2026-11-27"
          />
        </StockDrawerContext.Provider>
      </MemoryRouter>
    );
    fireEvent.click(screen.getByTitle(/查看 卡莱特/));
    expect(openStockDrawer.mock.calls[0][0]).toMatchObject({
      initialTab: "lhb",
      lhbDate: "2026-11-27",
    });
  });

  it("无 Provider 且无 Router 时降级为普通链接，单测独立渲染列定义不报错", () => {
    const { container } = render(<StockLink symbol="000001.SZ" name="平安银行" />);
    const link = container.querySelector("a.stock-link");
    expect(link).toBeTruthy();
    expect(link.getAttribute("href")).toBe("/stocks/000001.SZ");
  });

  it("抽屉「查看详情」跳转到个股行情全部内容", async () => {
    function Trigger() {
      const ctx = useContext(StockDrawerContext);
      useEffect(() => {
        ctx.openStockDrawer({
          symbol: "600000.SH", name: "浦发银行", initialTab: "lhb",
        });
      }, [ctx]);
      return null;
    }
    render(
      <MemoryRouter initialEntries={["/"]}>
        <StockDrawerProvider>
          <Trigger />
          <Routes>
            <Route path="/" element={<div>LIST PAGE</div>} />
            <Route path="/stocks/:symbol" element={<div>DETAIL PAGE</div>} />
          </Routes>
        </StockDrawerProvider>
      </MemoryRouter>
    );
    const label = await screen.findByText("查看详情");
    fireEvent.click(label.closest("button") || label);
    await waitFor(() => expect(screen.getByText("DETAIL PAGE")).toBeTruthy());
  });

  it("当日分时使用分时接口的昨收，涨跌幅轴有基准", async () => {
    api.get.mockImplementation((url) => {
      if (String(url).endsWith("/intraday")) {
        return Promise.resolve({
          previous_close: 10,
          points: [
            { time: "09:30", close: 11, volume: 100, amount: 1100 },
            { time: "15:00", close: 11, volume: 100, amount: 1100 },
          ],
        });
      }
      return Promise.resolve({});
    });
    function Trigger() {
      const ctx = useContext(StockDrawerContext);
      useEffect(() => {
        ctx.openStockDrawer({ symbol: "600000.SH", name: "浦发银行", initialTab: "intraday" });
      }, [ctx]);
      return null;
    }
    render(
      <MemoryRouter initialEntries={["/"]}>
        <StockDrawerProvider>
          <Trigger />
        </StockDrawerProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(mockEChart.props?.option).toBeTruthy());
    expect(api.get).toHaveBeenCalledWith("/api/stocks/600000.SH/intraday");
    const { option } = mockEChart.props;
    expect(option.yAxis[1].show).toBe(true);
    expect(option.yAxis[1].max).toBeCloseTo(11.5, 10);
    expect(option.tooltip.formatter([{ dataIndex: 0 }])).toContain("涨跌幅：+10.00%");
  });

  it("抽屉日 K 加载筹码，并随悬停交易日刷新", async () => {
    const chipPayload = (asOf) => ({
      as_of: asOf,
      average_cost: 10.2,
      profit_ratio_pct: 68,
      points: [{ price: 10, weight_pct: 100 }],
    });
    api.get.mockImplementation((url, params) => Promise.resolve(
      chipPayload(params?.end || "2026-11-27"),
    ));
    function Trigger() {
      const ctx = useContext(StockDrawerContext);
      useEffect(() => {
        ctx.openStockDrawer({ symbol: "600000.SH", name: "浦发银行" });
      }, [ctx]);
      return null;
    }
    render(
      <MemoryRouter initialEntries={["/"]}>
        <StockDrawerProvider>
          <Trigger />
        </StockDrawerProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.as_of).toBe("2026-11-27"));
    expect(mockKlineChart.props.chipLoading).toBe(false);
    expect(api.get).toHaveBeenCalledWith("/api/stocks/600000.SH/chip-distribution", undefined);

    act(() => mockKlineChart.props.onCrosshairChange({ kLineData: { date: "2026-11-20" } }));
    await waitFor(() => expect(api.get).toHaveBeenLastCalledWith(
      "/api/stocks/600000.SH/chip-distribution",
      { end: "2026-11-20" },
    ));
    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.as_of).toBe("2026-11-20"));
  });
});
