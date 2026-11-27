// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api.js";
import TasksPage from "./TasksPage.jsx";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(), post: vi.fn(), del: vi.fn() },
  errorText: (error) => error?.message || String(error),
}));

const TASK = {
  task_id: 1,
  name: "日终链路补跑 2026-11-23",
  kind: "daily_pipeline",
  status: "succeeded",
  progress_current: 12,
  progress_total: 12,
  result: { run_id: 981, status: "degraded" },
  source_type: "pipeline_run",
  source_id: "981",
  params: { trade_date: "2026-11-23" },
  retry_attempt: 0,
  auto_retry_limit: 0,
};

const RUN = {
  run_id: 981,
  trade_date: "2026-11-23",
  status: "degraded",
  steps: [
    {
      name: "ingest",
      status: "ok",
      started_at: "2026-11-27T09:45:42",
      finished_at: "2026-11-27T09:49:20",
      detail: { symbols: 5574, written: 0, alt: { refreshed: { limit_pool: 170, margin: 2119 } } },
    },
    {
      name: "signals",
      status: "ok",
      detail: { signals: 175, strategies: 7 },
    },
    { name: "llm_analysis", status: "skipped", detail: { skipped: true, count: 0 } },
  ],
};

function mockApi() {
  api.get.mockImplementation(async (url) => {
    if (url === "/api/tasks") return [TASK];
    if (url === "/api/tasks/1") return TASK;
    if (url.endsWith("/logs")) return [];
    if (url.endsWith("/work-items")) {
      return [
        {
          work_item_id: 7,
          unit_key: "2026-11-26:limit_pool",
          channel: "limit_pool",
          status: "succeeded",
          row_count: 170,
        },
      ];
    }
    if (url === "/api/pipeline/runs/981") return RUN;
    throw new Error(`未 mock 的请求：${url}`);
  });
}

beforeEach(() => {
  window.matchMedia = vi.fn(() => ({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(), addListener: vi.fn(), removeListener: vi.fn(),
  }));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("任务详情展示链路步骤", () => {
  it("用中文展示步骤名，英文名作为辅助信息保留", async () => {
    mockApi();
    render(
      <MemoryRouter initialEntries={["/tasks?task=1"]}>
        <TasksPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText("行情与另类数据入库")).toBeTruthy();
    expect(screen.getByText("策略信号生成")).toBeTruthy();
    expect(screen.getByText("AI 研报分析")).toBeTruthy();
    // 英文原名仍在，便于对照后端日志
    expect(screen.getByText("ingest")).toBeTruthy();
  });

  it("步骤说明讲清楚做了什么", async () => {
    mockApi();
    render(
      <MemoryRouter initialEntries={["/tasks?task=1"]}>
        <TasksPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText(/5,574 只标的/)).toBeTruthy();
    expect(screen.getByText("175 条信号，覆盖 7 个策略")).toBeTruthy();
    expect(screen.getByText("3 分 38 秒")).toBeTruthy();
  });

  it("工作项渠道也显示中文", async () => {
    mockApi();
    render(
      <MemoryRouter initialEntries={["/tasks?task=1"]}>
        <TasksPage />
      </MemoryRouter>,
    );

    expect(await screen.findByText("涨停池")).toBeTruthy();
    expect(screen.getByText("2026-11-26 · 涨停池")).toBeTruthy();
  });
});
