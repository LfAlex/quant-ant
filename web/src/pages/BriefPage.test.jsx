// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dailyBrief } from "../api.js";
import BriefPage from "./BriefPage.jsx";

vi.mock("../hooks/useLatestTradeDate.js", async () => {
  const dayjs = (await import("dayjs")).default;
  return {
    default: () => ({
      tradeDate: dayjs("2026-11-27"),
      setTradeDate: vi.fn(),
      error: null,
    }),
  };
});

vi.mock("../api.js", () => ({
  dailyBrief: vi.fn(),
  errorText: (error) => error?.message || String(error),
}));

const BRIEF = {
  trade_date: "2026-11-27",
  generated_at: "2026-11-29T09:00:00+08:00",
  market: {
    empty: false,
    headline: "沪深300 +1.20%，涨 3200 / 跌 1800，情绪发酵（68 分），涨停 42 家",
    indexes: [{ name: "沪深300", pct_change: 1.2 }],
    breadth: { up: 3200, down: 1800 },
    limit_stats: { limit_up: 42, limit_break: 8 },
    stage: "发酵",
    trend: "升温",
    thermometer: 68,
  },
  portfolios: {
    count: 1,
    avg_day_return: 0.01,
    worst_drawdown: -0.05,
    items: [
      {
        portfolio_id: 4,
        strategy_id: 2,
        name: "M3演示策略",
        as_of: "2026-11-27",
        nav: 1010000,
        day_return: 0.01,
        drawdown: -0.05,
      },
    ],
  },
  health: {
    counts: { ok: 0, watch: 0, alert: 1 },
    items: [
      {
        strategy_id: 2,
        strategy_name: "M3演示策略",
        portfolio_id: 4,
        status: "alert",
        score: 30,
        as_of: "2026-11-27",
        reasons: ["当前回撤 -26.2%，已跌破 -18% 告警线"],
      },
    ],
  },
  pipeline: {
    latest: {
      run_id: 981,
      trade_date: "2026-11-27",
      status: "done",
      error: null,
      started_at: "2026-11-27T18:00:00+08:00",
      finished_at: "2026-11-27T18:20:00+08:00",
    },
    warn_steps: ["news"],
    failed_steps: [],
    lag_days: 0,
    failed_tasks_24h: 1,
  },
  alerts: { unread: 1, unread_other: 1, items: [] },
  todos: [
    {
      todo_id: "health-alert-2",
      severity: "critical",
      text: "策略「M3演示策略」健康告警：当前回撤 -26.2%，已跌破 -18% 告警线",
      link: "/portfolio?id=4",
    },
    {
      todo_id: "tasks-failed",
      severity: "warning",
      text: "过去 24 小时有 1 个任务失败",
      link: "/tasks",
    },
  ],
};

beforeEach(() => {
  window.matchMedia = vi.fn(() => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  dailyBrief.mockResolvedValue(BRIEF);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderPage() {
  return render(
    <MemoryRouter>
      <BriefPage />
    </MemoryRouter>,
  );
}

describe("每日简报页", () => {
  it("默认按最新交易日查询并展示日期", async () => {
    renderPage();

    expect(await screen.findByText(BRIEF.market.headline)).toBeTruthy();
    expect(dailyBrief).toHaveBeenCalledWith("2026-11-27");
    expect(screen.getByText("2026-11-27")).toBeTruthy();
  });

  it("展示市场一句话与情绪标签", async () => {
    const { container } = renderPage();

    expect(await screen.findByText(BRIEF.market.headline)).toBeTruthy();
    expect(screen.getByText("发酵 · 升温")).toBeTruthy();
    // antd Statistic 会把数值拆成多个 span，按整段文本断言
    expect(container.textContent).toContain("+1.20%");
    expect(container.textContent).toContain("3200 / 1800");
  });

  it("按严重程度列出待办并带跳转链接", async () => {
    renderPage();

    const alertText = await screen.findByText(BRIEF.todos[0].text);
    expect(alertText.closest("a").getAttribute("href")).toBe("/portfolio?id=4");
    expect(screen.getByText("严重")).toBeTruthy();
    expect(screen.getByText("过去 24 小时有 1 个任务失败")).toBeTruthy();
  });

  it("展示组合健康状态与链路警告", async () => {
    renderPage();

    expect(await screen.findByText("告警 30")).toBeTruthy();
    expect(screen.getByText("M3演示策略")).toBeTruthy();
    expect(screen.getByText("+1.00%")).toBeTruthy();
    expect(screen.getByText("news")).toBeTruthy();
    expect(screen.getByText("近 24h 失败任务 1")).toBeTruthy();
  });
});
