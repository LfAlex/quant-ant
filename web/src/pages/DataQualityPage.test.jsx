// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dataQuality } from "../api.js";
import DataQualityPage from "./DataQualityPage.jsx";

vi.mock("../api.js", () => ({
  dataQuality: vi.fn(),
  errorText: (error) => error?.message || String(error),
}));

const REPORT = {
  trade_date: "2026-11-27",
  generated_at: "2026-11-29T13:00:00+08:00",
  summary: { status: "warn", ok: 2, warn: 1, fail: 0, skip: 0 },
  categories: {
    market: "行情数据",
    factor: "因子",
    aux: "辅助数据",
  },
  checks: [
    {
      key: "daily",
      name: "日线行情",
      category: "market",
      status: "ok",
      detail: "5580 个标的文件，最近写入 11-28 10:46",
      latest: "2026-11-28",
      expected: "2026-11-27",
      metric: 5580,
    },
    {
      key: "factors",
      name: "因子值",
      category: "factor",
      status: "warn",
      detail: "当日缺 1/30：margin_change_5d",
      latest: null,
      expected: "2026-11-27",
      metric: 0.966,
    },
    {
      key: "aux_fund_flow",
      name: "资金流",
      category: "aux",
      status: "ok",
      detail: "最新 2026-11-27，5574 行",
      latest: "2026-11-27",
      expected: "2026-11-27",
      metric: 5574,
    },
  ],
};

describe("DataQualityPage", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));
    dataQuality.mockResolvedValue(REPORT);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("renders summary and grouped checks", async () => {
    render(<DataQualityPage />);

    expect(await screen.findByText("需要关注")).toBeTruthy();
    expect(screen.getByText(/正常 2 · 警告 1/)).toBeTruthy();
    expect(screen.getAllByText("行情数据").length).toBeGreaterThan(0);
    expect(await screen.findByText("日线行情")).toBeTruthy();
    expect(screen.getByText("因子值")).toBeTruthy();
    expect(screen.getByText("资金流")).toBeTruthy();
    expect(screen.getByText("当日缺 1/30：margin_change_5d")).toBeTruthy();
    expect(dataQuality).toHaveBeenCalled();
  });
});
