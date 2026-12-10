// @vitest-environment jsdom
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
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
    return <div data-testid="kline-chart">{props.toolbar}</div>;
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

function renderReplay() {
  return render(
    <MemoryRouter initialEntries={["/kline-training/replay/session-1"]}>
      <Routes>
        <Route path="/kline-training/replay/:sessionId" element={<KlineTrainingSessionPage replay />} />
        <Route path="/kline-training/:sessionId" element={<KlineTrainingSessionPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

function finishedSession(overrides = {}) {
  return {
    ...activeSession,
    status: "finished",
    revision: 4,
    identity: { name: "测试银行", symbol: "600000.SH" },
    equity_curve: [{ seq: 1, index: 0, equity: 12000 }],
    result: {
      training_return_pct: 20,
      buy_hold_return_pct: 5,
      excess_return_pct: 15,
      max_drawdown_pct: 3,
      closed_round_trips: 1,
      win_rate_pct: 100,
      final_equity: 12000,
      end_reason: "early",
      round_trips: [{
        buy_index: 0, buy_price: 10, quantity: 1000,
        sell_index: 0, sell_price: 12, pnl: 2000, return_pct: 20,
      }],
    },
    ...overrides,
  };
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
      { ma: "5,10,20,60" },
    );
  });

  it("操作推进时图表走增量而非全量重载", async () => {
    const user = userEvent.setup();
    const withNewBar = {
      ...activeSession,
      revision: 4,
      bars: [...activeSession.bars, { ...activeSession.bars[0], seq: 2, cursor: 1 }],
    };
    api.post.mockResolvedValue(withNewBar);
    renderSession();
    await screen.findByRole("button", { name: "买入（B）" });

    const versionBefore = mockKlineChart.props.dataVersion;
    expect(versionBefore).not.toContain("revision");
    expect(versionBefore).not.toContain("3"); // 旧实现含 revision=3
    // 活跃训练不定位到起点，仍在最新 K 线
    expect(mockKlineChart.props.fitTrainingRange).toBe(false);

    await user.keyboard("{Enter}");
    await waitFor(() => expect(mockKlineChart.props.increment).not.toBeNull());

    // revision 变化不改变 dataVersion，只追加新 K 线
    expect(mockKlineChart.props.dataVersion).toBe(versionBefore);
    expect(mockKlineChart.props.increment).toHaveLength(1);
  });

  it("Shift+B 和 Shift+S 分别提交半仓买卖", async () => {
    const user = userEvent.setup();
    renderSession();
    await screen.findByRole("button", { name: "买入（B）" });

    await user.keyboard("{Shift>}b{/Shift}");
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      { action: "buy", expected_revision: 3, period: "day", position: "half" },
      { ma: "5,10,20,60" },
    ));
    await user.keyboard("{Shift>}s{/Shift}");
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      { action: "sell", expected_revision: 4, period: "day", position: "half" },
      { ma: "5,10,20,60" },
    ));
    expect(api.post).toHaveBeenCalledTimes(2);
  });
});

describe("训练周期切换", () => {
  it("切到周线后买入/卖出/观望仍可用，并按周线提交", async () => {
    const user = userEvent.setup();
    const weekSession = {
      ...activeSession,
      period: "week",
      period_mode: "switchable",
      next_available: { day: true, week: true, month: true },
      bars: [{ seq: 1, training_day_start: 0, training_day_end: 2, open: 10, high: 12, low: 9, close: 11, volume: 3000, ma: {} }],
    };
    api.get.mockImplementation((url, params) => Promise.resolve(
      params?.period === "week" ? weekSession : { ...activeSession, period_mode: "switchable" },
    ));
    api.post.mockResolvedValue({ ...weekSession, revision: 4 });
    renderSession();
    await screen.findByRole("button", { name: "买入（B）" });

    await user.click(screen.getByText("周 K"));
    await waitFor(() => expect(api.get).toHaveBeenLastCalledWith(
      "/api/kline-training/sessions/session-1",
      { period: "week", ma: "5,10,20,60" },
    ));

    const buy = await screen.findByRole("button", { name: "买入（B）" });
    expect(buy.disabled).toBe(false);
    expect(screen.getByRole("button", { name: "卖出（S）" }).disabled).toBe(false);
    expect(screen.getByRole("button", { name: /观望/ }).disabled).toBe(false);
    expect(screen.queryByText(/已无后续可揭示的 K 线/)).toBeNull();

    await user.click(buy);
    await user.click(await screen.findByRole("menuitem", { name: "全仓买入" }));
    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/actions",
      { action: "buy", expected_revision: 3, period: "week" },
      { ma: "5,10,20,60" },
    ));
  });
});

describe("训练结束总结", () => {
  it("结束训练时弹出本次总结，关闭后才进入回放", async () => {
    const user = userEvent.setup();
    api.post.mockResolvedValue(finishedSession());
    renderSession();
    await screen.findByRole("button", { name: "买入（B）" });

    await user.keyboard("{Enter}");

    // 总结弹窗出现，且未被立即跳到回放页
    const summary = await screen.findByText("本次训练总结");
    expect(summary).toBeTruthy();
    expect(screen.getAllByText("训练收益率").length).toBeGreaterThanOrEqual(1);
    // 弹窗打开时尚未跳到回放路由，回放页才有"只读模式"标签
    expect(screen.getByRole("button", { name: "查看完整回放" })).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "查看完整回放" }));
    await waitFor(() => expect(screen.queryByText("本次训练总结")).toBeNull());
  });

  it("总结弹窗里可直接开启下一局并进入新训练", async () => {
    const user = userEvent.setup();
    api.post.mockImplementation((url) => Promise.resolve(
      url === "/api/kline-training/sessions" ? { ...activeSession, session_id: "session-2" } : finishedSession(),
    ));
    api.get.mockImplementation((url) => Promise.resolve(
      url.includes("session-2") ? { ...activeSession, session_id: "session-2" } : activeSession,
    ));
    renderSession();
    await screen.findByRole("button", { name: "买入（B）" });

    await user.keyboard("{Enter}");
    await screen.findByText("本次训练总结");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: /开启下一局/ }));

    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions",
      { total_bars: 60 },
      { ma: "5,10,20,60" },
    ));
    await waitFor(() => expect(api.get).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-2",
      { period: "day", ma: "5,10,20,60" },
    ));
    await waitFor(() => expect(screen.queryByText("本次训练总结")).toBeNull());
  });

  it("只读回放页顶部提供开启下一局按钮", async () => {
    const user = userEvent.setup();
    api.get.mockImplementation((url) => Promise.resolve(
      url.includes("session-2") ? { ...activeSession, session_id: "session-2" } : finishedSession(),
    ));
    api.post.mockResolvedValue({ ...activeSession, session_id: "session-2" });
    renderReplay();

    await waitFor(() => expect(mockKlineChart.props).toBeTruthy());
    expect(mockKlineChart.props.fitTrainingRange).toBe(true);

    await user.click(await screen.findByRole("button", { name: /开启下一局/ }));

    await waitFor(() => expect(api.post).toHaveBeenCalledWith(
      "/api/kline-training/sessions",
      { total_bars: 60 },
      { ma: "5,10,20,60" },
    ));
    await waitFor(() => expect(api.get).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-2",
      { period: "day", ma: "5,10,20,60" },
    ));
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
      { ma: "5,10,20,60" },
    );
    expect(chipRequests().at(-1)[1]).toEqual({ period: "day", cursor: 42 });
  });
});

describe("训练专注模式", () => {
  it("进入后铺满视口布局，退出后恢复", async () => {
    const user = userEvent.setup();
    const { container } = renderSession();
    await screen.findByTestId("kline-chart");

    await user.click(screen.getByRole("button", { name: /专注模式/ }));
    const root = container.querySelector(".page-stack");
    expect(root.classList.contains("training-focus")).toBe(true);
    expect(mockKlineChart.props.fillHeight).toBe(true);
    expect(screen.getByText(/专注模式 · 训练中/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /退出专注/ }));
    expect(root.classList.contains("training-focus")).toBe(false);
    expect(mockKlineChart.props.fillHeight).toBe(false);
  });

  it("训练结束后在专注模式显示已揭示的股票名称", async () => {
    api.get.mockResolvedValue(finishedSession());
    const user = userEvent.setup();
    const { container } = renderReplay();
    await screen.findByTestId("kline-chart");

    await user.click(screen.getByRole("button", { name: /专注模式/ }));

    const focusBar = container.querySelector(".training-focus-bar");
    expect(within(focusBar).getByText("测试银行（600000.SH）")).toBeTruthy();
  });
});
