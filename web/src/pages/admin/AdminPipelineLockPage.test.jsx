// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { adminApi } from "../../api.js";
import AdminPipelineLockPage from "./AdminPipelineLockPage.jsx";

vi.mock("../../api.js", () => ({
  adminApi: {
    pipelineLock: vi.fn(),
    releasePipelineLock: vi.fn(),
  },
  errorText: (error) => error?.message || String(error),
}));

const STALE_STATUS = {
  key: 1903190126,
  held: true,
  holder: {
    pid: 2883764,
    state: "idle",
    backend_start: "2026-11-27T20:00:00+08:00",
    query_start: "2026-11-27T20:10:00+08:00",
    application_name: "",
    idle_seconds: 7200,
    stale: true,
  },
  holders: [],
  running_runs: [
    { run_id: 2040, trade_date: "2026-11-28", mode: "scheduled", started_at: "2026-11-28T20:00:05+08:00" },
  ],
};

const FREE_STATUS = {
  key: 1903190126,
  held: false,
  holder: null,
  holders: [],
  running_runs: [],
};

describe("AdminPipelineLockPage", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("展示僵尸持锁信息并在确认后调用释放接口", async () => {
    adminApi.pipelineLock.mockResolvedValueOnce(STALE_STATUS).mockResolvedValue(FREE_STATUS);
    adminApi.releasePipelineLock.mockResolvedValue({
      released: true,
      terminated: [2883764],
      abandoned_runs: [2040],
      remaining: FREE_STATUS,
    });

    render(<AdminPipelineLockPage />);

    expect(await screen.findByText("锁被僵尸会话占用")).toBeTruthy();
    expect(screen.getByText("2883764")).toBeTruthy();
    expect(screen.getByText("僵尸会话")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "释放日终锁" }));
    fireEvent.click(await screen.findByRole("button", { name: "释 放" }));

    await waitFor(() => {
      expect(adminApi.releasePipelineLock).toHaveBeenCalledTimes(1);
    });
    expect(await screen.findByText("当前没有日终运行持锁")).toBeTruthy();
  });

  it("无锁时释放按钮不可用", async () => {
    adminApi.pipelineLock.mockResolvedValue(FREE_STATUS);
    render(<AdminPipelineLockPage />);

    expect(await screen.findByText("当前没有日终运行持锁")).toBeTruthy();
    const button = screen.getByRole("button", { name: "释放日终锁" });
    expect(button.disabled).toBe(true);
  });
});
