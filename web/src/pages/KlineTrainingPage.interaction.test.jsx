// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { api } from "../api.js";
import { KlineTrainingSessionPage } from "./KlineTrainingPage.jsx";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(), post: vi.fn() },
  errorText: (error) => error?.message || String(error),
}));
vi.mock("../components/EChart.jsx", () => ({ default: () => <div data-testid="echart" /> }));
vi.mock("../components/intraday.js", () => ({ buildIntradayOption: () => ({}) }));
const mockKlineChart = vi.hoisted(() => ({ props: null }));

vi.mock("../components/KLineChartView.jsx", () => ({
  default: (props) => {
    mockKlineChart.props = props;
    return <div data-testid="kline-chart" />;
  },
  buildCandleTooltip: () => [],
  formatSequenceTime: (timestamp) => `第 ${timestamp} 根`,
  toSequentialChartData: (bar) => ({ ...bar }),
}));

const activeSession = {
  session_id: "session-1",
  status: "active",
  period: "day",
  period_mode: "fixed",
  snapshot_version: 4,
  revision: 3,
  visible_count: 1,
  total_bars: 60,
  current_index: 0,
  initial_visible_bars: 1,
  next_available: { day: true },
  has_context: false,
  bars: [{ seq: 1, open: 10, high: 11, low: 9, close: 10.5, volume: 1000, ma: {} }],
  actions: [],
  account: {
    cash: 10000,
    quantity: 1000,
    position_pct: 50,
    market_value: 10500,
    floating_pnl: 500,
    total_equity: 20500,
    initial_cash: 10000,
    training_return_pct: 105,
  },
};

function renderSession() {
  return render(
    <MemoryRouter initialEntries={["/kline-training/session-1"]}>
      <Routes>
        <Route path="/kline-training/:sessionId" element={<KlineTrainingSessionPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mockKlineChart.props = null;
  window.matchMedia = vi.fn(() => ({
    matches: false,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  window.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  api.get.mockResolvedValue(activeSession);
  api.post.mockResolvedValue({ ...activeSession, revision: activeSession.revision + 1 });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("训练仓位菜单交互", () => {
  it.each([
    ["buy", "买入（B）", "全仓买入", "full"],
    ["buy", "买入（B）", "半仓买入", "half"],
    ["buy", "买入（B）", "三分之一仓买入", "third"],
    ["buy", "买入（B）", "四分之一仓买入", "quarter"],
    ["sell", "卖出（S）", "全部卖出", "full"],
    ["sell", "卖出（S）", "半仓卖出", "half"],
    ["sell", "卖出（S）", "三分之一仓卖出", "third"],
    ["sell", "卖出（S）", "四分之一仓卖出", "quarter"],
  ])("点击仓位菜单只提交一笔正确请求", async (action, buttonName, label, position) => {
    const user = userEvent.setup();
    renderSession();

    await user.click(await screen.findByRole("button", { name: buttonName }));
    await user.click(await screen.findByRole("menuitem", { name: label }));

    await waitFor(() => expect(api.post).toHaveBeenCalledTimes(1));
    expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      {
        action,
        expected_revision: 3,
        period: "day",
        ...(position === "full" ? {} : { position }),
      },
    );
  });

  it("Shift+B 和 Shift+S 分别提交半仓买卖", async () => {
    const user = userEvent.setup();
    renderSession();
    await screen.findByRole("button", { name: "买入（B）" });

    await user.keyboard("{Shift>}b{/Shift}");
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      { action: "buy", expected_revision: 3, period: "day", position: "half" },
    ));
    await user.keyboard("{Shift>}s{/Shift}");
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      { action: "sell", expected_revision: 4, period: "day", position: "half" },
    ));
    expect(api.post).toHaveBeenCalledTimes(2);
  });
});

describe("训练筹码联动", () => {
  it("默认末根、快速光标防抖与缓存，并在动作推进后刷新", async () => {
    const session = {
      ...activeSession,
      bars: [
        { ...activeSession.bars[0], cursor: 40 },
        { ...activeSession.bars[0], seq: 2, cursor: 41, close: 10.8 },
      ],
    };
    const chip = (cursor) => ({
      cursor,
      revision: cursor === 42 ? 4 : 3,
      latest_close: 10.8,
      average_cost: 10.2,
      profit_ratio_pct: 68,
      points: [{ price: 10.2, weight_pct: 100 }],
    });
    api.get.mockImplementation((url, params) => Promise.resolve(
      url.includes("/chip-distribution") ? chip(params.cursor) : session,
    ));
    api.post.mockResolvedValue({
      ...session,
      revision: 4,
      bars: [...session.bars, { ...session.bars[0], seq: 3, cursor: 42, close: 11 }],
    });
    const user = userEvent.setup();
    renderSession();

    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.cursor).toBe(41));
    act(() => {
      mockKlineChart.props.onCrosshairChange({ kLineData: { cursor: 39 } });
      mockKlineChart.props.onCrosshairChange({ kLineData: { cursor: 40 } });
    });
    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.cursor).toBe(40));
    const chipRequests = () => api.get.mock.calls.filter(
      ([url]) => url.includes("/chip-distribution"),
    );
    expect(chipRequests().map(([, params]) => params.cursor)).toEqual([41, 40]);

    act(() => mockKlineChart.props.onCrosshairChange({ kLineData: { cursor: 41 } }));
    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.cursor).toBe(41));
    act(() => mockKlineChart.props.onCrosshairChange({ kLineData: { cursor: 40 } }));
    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.cursor).toBe(40));
    expect(chipRequests()).toHaveLength(2);

    await user.keyboard("{Enter}");
    await waitFor(() => expect(mockKlineChart.props?.chipDistribution?.cursor).toBe(42));
    expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      { action: "hold", expected_revision: 3, period: "day" },
    );
    expect(chipRequests().at(-1)[1]).toEqual({ period: "day", cursor: 42 });
  });
});
