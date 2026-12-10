// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(async () => []) },
  errorText: (error) => String(error?.message || error),
  walkForwardRuns: vi.fn(async () => []),
  walkForwardRun: vi.fn(async () => ({})),
  walkForwardStart: vi.fn(async () => ({ task_id: 1 })),
}));

import { walkForwardRun, walkForwardRuns, walkForwardStart } from "../api.js";
import WalkForwardPanel from "./WalkForwardPanel.jsx";

const STRATEGIES = [
  { strategy_id: 2, name: "M3演示策略", version: 1, status: "active" },
  { strategy_id: 14, name: "多因子综合v1", version: 3, status: "active" },
];

const RUN = {
  wf_id: 11,
  strategy_id: 2,
  strategy_name: "M3演示策略",
  status: "done",
  params: {},
  summary: {
    verdict: "fail",
    reasons: ["样本外夏普 -2.31 ≤ -0.5"],
    anchor: "2026-11-27",
    folds: 2,
    positive_folds: 0,
    oos_return: -0.4248,
    oos_sharpe: -2.3071,
    sharpe_decay: 2.6199,
    train_months: 6,
    test_months: 3,
    window: { start: "2025-11-28", end: "2026-11-27" },
  },
  error: null,
  task_id: 7,
  started_at: "2026-11-29T10:00:00+08:00",
  finished_at: "2026-11-29T10:01:00+08:00",
  folds: [],
};

beforeEach(() => {
  window.matchMedia =
    window.matchMedia ||
    (() => ({
      matches: false,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }));
  walkForwardRuns.mockResolvedValue([RUN]);
  walkForwardRun.mockResolvedValue({
    ...RUN,
    folds: [
      {
        index: 1,
        train_range: ["2025-11-28", "2026-05-27"],
        test_range: ["2026-05-28", "2026-08-27"],
        train: { total_return: 0.1, sharpe: 1.2, fills: 150 },
        test: { total_return: -0.2496, sharpe: -1.9, fills: 188 },
      },
    ],
  });
  walkForwardStart.mockClear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("WalkForwardPanel", () => {
  it("shows latest verdict per strategy and submits a revalidation", async () => {
    render(<WalkForwardPanel strategies={STRATEGIES} />);

    expect(await screen.findByText("失效")).toBeTruthy();
    expect(screen.getByText("未复验")).toBeTruthy();
    expect(screen.getByText("-42.5%")).toBeTruthy();
    expect(screen.getByText("-2.31")).toBeTruthy();
    expect(screen.getByText("0/2")).toBeTruthy();

    fireEvent.click(screen.getAllByText("立即复验")[0]);
    await waitFor(() => expect(walkForwardStart).toHaveBeenCalledWith(2));
  });

  it("opens detail with fold table and reasons", async () => {
    render(<WalkForwardPanel strategies={STRATEGIES} />);
    await screen.findByText("失效");

    fireEvent.click(screen.getAllByText("详情")[0]);
    expect(await screen.findByText("复验详情 · M3演示策略 #11")).toBeTruthy();
    expect(walkForwardRun).toHaveBeenCalledWith(11);
    expect(screen.getByText("样本外夏普 -2.31 ≤ -0.5")).toBeTruthy();
    expect(await screen.findByText("2026-05-28 ~ 2026-08-27")).toBeTruthy();
    expect(screen.getByText("-25.0%")).toBeTruthy();
  });
});
