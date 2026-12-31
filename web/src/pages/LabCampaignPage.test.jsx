// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../components/EChart.jsx", () => ({ default: () => <div data-testid="echart" /> }));

vi.mock("../api.js", () => ({
  downloadJson: vi.fn(),
  errorText: (error) => String(error?.message || error),
  labCampaign: vi.fn(),
  labIterations: vi.fn(),
  labCampaignDiagnostics: vi.fn(),
  labCampaignPause: vi.fn(),
  labCampaignReport: vi.fn(),
  labCampaignStart: vi.fn(),
  labCampaignStop: vi.fn(),
}));

import {
  labCampaign,
  labIterations,
  labCampaignDiagnostics,
  labCampaignReport,
  labCampaignStart,
} from "../api.js";
import LabCampaignPage from "./LabCampaignPage.jsx";

const CAMPAIGN = {
  campaign_id: 1,
  name: "动量增强研究",
  goal: "验证动量增强",
  status: "running",
  base_strategy_name: "基线策略",
  base_version: 2,
  budget: { trials: 20 },
  usage: { trials: 6 },
  trials_total: 2,
  trials_by_status: { scored: 1, failed: 1 },
  current_generation: null,
  created_at: "2026-12-01T09:00:00+08:00",
  updated_at: "2026-12-12T10:00:00+08:00",
};

const GENERATION = {
  generation_id: 11,
  generation_no: 2,
  status: "open",
  n_trial: 2,
  n_eff: null,
  pbo: null,
  n_eff_indeterminate: true,
  pbo_indeterminate: true,
  determinate: false,
  created_at: "2026-12-10T09:00:00+08:00",
  closed_at: null,
  ranking: [],
  ranking_error: null,
  n_trial_candidates: 2,
};

const REPORT = {
  campaign: CAMPAIGN,
  generations: [GENERATION],
  generation: GENERATION,
  candidates: [
    {
      trial_id: 101,
      action_type: "patch_config",
      status: "scored",
      psr: 0.97,
      dsr: 0.62,
      sample_n: 120,
      coverage: 0.98,
      verdict: "ok",
      indeterminate: false,
      rank: 1,
      defaulted_fields: ["selection.top_n"],
      error_code: null,
      error_detail: null,
      metrics: { sharpe_ratio: 1.2, annualized_return: 0.15, max_drawdown: -0.08 },
      window_name: "research",
    },
    {
      trial_id: 102,
      action_type: "adjust_weights",
      status: "failed",
      psr: null,
      dsr: null,
      sample_n: 0,
      coverage: null,
      verdict: "insufficient",
      indeterminate: true,
      rank: 2,
      defaulted_fields: [],
      error_code: "DATA_INSUFFICIENT",
      error_detail: "无 bar 数据",
      metrics: {},
      window_name: "research",
    },
  ],
};

const DIAGNOSTICS = {
  campaign_id: 1,
  generation_id: 11,
  n_trial: 2,
  by_status: { failed: 1, scored: 1 },
  failures: [
    { error_code: "DATA_INSUFFICIENT", count: 1, trial_ids: [102], samples: ["无 bar 数据"] },
  ],
  defaulted_fields: { "selection.top_n": 1 },
  data_unavailable: { count: 1, trial_ids: [102] },
  generated_at: "2026-12-12T10:00:00",
};

function renderPage(path = "/lab/campaigns/1") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/lab/campaigns/:campaignId" element={<LabCampaignPage />} />
      </Routes>
    </MemoryRouter>
  );
}

describe("研究项目详情", () => {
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
    labCampaign.mockResolvedValue(CAMPAIGN);
    labCampaignReport.mockResolvedValue(REPORT);
    labCampaignDiagnostics.mockResolvedValue(DIAGNOSTICS);
    labCampaignStart.mockResolvedValue(CAMPAIGN);
  });

  it("同时展示 N_eff/PBO 不可判定、候选门禁与默认字段", async () => {
    renderPage();

    expect(await screen.findByText(/第 2 代（open）/)).toBeTruthy();
    expect(screen.getByText("N_trial")).toBeTruthy();
    expect(screen.getByText("N_eff")).toBeTruthy();
    expect(screen.getByText("PBO")).toBeTruthy();
    expect(screen.getAllByText("不可判定").length).toBeGreaterThanOrEqual(3);
    expect(screen.getByText("样本不足")).toBeTruthy();
    expect(screen.getByText("selection.top_n")).toBeTruthy();
    expect(screen.getAllByText("DATA_INSUFFICIENT").length).toBeGreaterThan(0);
    expect(screen.getByText("数据不可用候选 1 个")).toBeTruthy();
    expect(screen.getByText("夏普 1.20 · 年化 15.00% · 回撤 -8.00%")).toBeTruthy();
    expect(labCampaignDiagnostics).toHaveBeenCalledWith(1, { generation_id: 11 });
  });

  it("运行卡按钮按状态启用，启动需二次确认", async () => {
    const user = userEvent.setup();
    labCampaign.mockResolvedValue({ ...CAMPAIGN, status: "paused" });
    labCampaignReport.mockResolvedValue({
      ...REPORT,
      campaign: { ...CAMPAIGN, status: "paused" },
    });
    renderPage();

    expect((await screen.findAllByText("已暂停")).length).toBeGreaterThan(0);
    const startButtons = screen.getAllByRole("button", { name: /启动/ });
    expect(startButtons[0].disabled).toBe(false);
    const pauseButton = screen.getByRole("button", { name: /暂停/ });
    expect(pauseButton.disabled).toBe(true);

    await user.click(startButtons[0]);
    expect(await screen.findByText("启动研究项目")).toBeTruthy();
    await waitFor(() =>
      expect(document.querySelector(".ant-popconfirm-buttons .ant-btn-primary")).toBeTruthy()
    );
    await user.click(document.querySelector(".ant-popconfirm-buttons .ant-btn-primary"));
    await waitFor(() => expect(labCampaignStart).toHaveBeenCalledWith(1));
  });

  it("模型研究展示候选差异和次日确认", async () => {
    labCampaign.mockResolvedValue({ ...CAMPAIGN, status: "paused", protocol: { agent: true } });
    labIterations.mockResolvedValue({
      campaign_status: "paused", strategy_id: 7, notes: [],
      turns: [{ round_no: 1, action_type: "patch_config", trial_id: 24, status: "scored",
        comparison: { delta: { total_return: 0.012 } } }],
      next_day: { plan: [{ symbol: "600000.SH", action: "按条件确认" }], by_confirmation: {} },
    });
    renderPage();
    expect(await screen.findByText("调整配置 #24")).toBeTruthy();
    expect(screen.getByText("1.20%")).toBeTruthy();
    expect(screen.getByText("按条件确认")).toBeTruthy();
  });

  it("无代次时给出启动提示", async () => {
    labCampaignReport.mockResolvedValue({
      campaign: CAMPAIGN,
      generations: [],
      generation: null,
      candidates: [],
    });
    labCampaignDiagnostics.mockResolvedValue({
      ...DIAGNOSTICS,
      n_trial: 0,
      failures: [],
      data_unavailable: { count: 0, trial_ids: [] },
      defaulted_fields: {},
    });
    renderPage();

    expect(await screen.findByText("项目还没有代次，启动后会开启第 1 代")).toBeTruthy();
    expect(screen.getByText("本代还没有候选")).toBeTruthy();
  });
});
