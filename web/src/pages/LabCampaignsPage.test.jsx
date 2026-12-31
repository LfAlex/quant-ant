// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api.js", () => ({
  errorText: (error) => String(error?.message || error),
  labCampaigns: vi.fn(),
  labPublishes: vi.fn(),
  labUsage: vi.fn(),
}));

import { labCampaigns, labPublishes, labUsage } from "../api.js";
import LabCampaignsPage from "./LabCampaignsPage.jsx";

const CAMPAIGN = {
  campaign_id: 1,
  name: "动量增强研究",
  goal: "验证动量增强",
  status: "running",
  base_strategy_name: "基线策略",
  base_version: 2,
  budget: { trials: 20, tokens: 100000 },
  usage: { trials: 5, tokens: 25000 },
  trial_count: 6,
  scored_count: 4,
  current_generation_no: 2,
  created_at: "2026-12-01T09:00:00+08:00",
};

describe("研究项目列表", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    labCampaigns.mockResolvedValue({ items: [CAMPAIGN], total: 1, limit: 200, offset: 0 });
    labUsage.mockResolvedValue({ items: [{ campaign_id: 1, level: "ok" }] });
    labPublishes.mockResolvedValue({
      items: [
        {
          publish_id: 5,
          campaign_id: 1,
          from_version: 1,
          to_version: 2,
          status: "active",
          published_by: "alice",
          published_at: "2026-12-10T15:00:00+08:00",
        },
      ],
      total: 1,
    });
  });

  it("展示名称、状态、基线、预算条、当前代与最近发布", async () => {
    render(
      <MemoryRouter>
        <LabCampaignsPage />
      </MemoryRouter>
    );

    expect(await screen.findByText("动量增强研究")).toBeTruthy();
    expect(screen.getByText("运行中")).toBeTruthy();
    expect(screen.getAllByText("基线策略").length).toBeGreaterThan(0);
    expect(screen.getByText("v2")).toBeTruthy();
    expect(screen.getByText("实验数")).toBeTruthy();
    expect(screen.getByText("5/20")).toBeTruthy();
    expect(screen.getByText("第 2 代")).toBeTruthy();
    expect(screen.getByText(/候选 6 · 已评分 4/)).toBeTruthy();
    expect(screen.getByText(/v1 → v2/)).toBeTruthy();
    expect(labCampaigns).toHaveBeenCalledWith({ limit: 200 });
    expect(labPublishes).toHaveBeenCalledWith({ limit: 200 });
  });

  it("总开关关闭时提示 AI 研究未开启", async () => {
    const disabled = Object.assign(new Error("AI 研究总开关未开启"), { status: 503 });
    labCampaigns.mockRejectedValue(disabled);
    labUsage.mockRejectedValue(disabled);
    labPublishes.mockRejectedValue(disabled);

    render(
      <MemoryRouter>
        <LabCampaignsPage />
      </MemoryRouter>
    );

    expect(await screen.findByText("AI 研究未开启")).toBeTruthy();
    expect(screen.getByText(/QUANT_RESEARCH_AI_ENABLED/)).toBeTruthy();
  });
});
