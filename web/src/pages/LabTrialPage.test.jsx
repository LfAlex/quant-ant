// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../components/EChart.jsx", () => ({ default: () => <div data-testid="echart" /> }));

vi.mock("../api.js", () => ({
  api: { get: vi.fn() },
  downloadJson: vi.fn(),
  errorText: (error) => String(error?.message || error),
  labArtifactPath: (trialId, artifactId) =>
    `/api/lab/trials/${trialId}/artifacts/${artifactId}`,
  labCampaign: vi.fn(),
  labCampaignReport: vi.fn(),
  labTrial: vi.fn(),
  labTrialDiagnostics: vi.fn(),
}));

import {
  api,
  labCampaign,
  labCampaignReport,
  labTrial,
  labTrialDiagnostics,
} from "../api.js";
import LabTrialPage from "./LabTrialPage.jsx";

const BASELINE = {
  name: "动量增强",
  selection: { top_n: 20 },
  factors: [{ name: "momentum_20", weight: 1 }],
};

const CAMPAIGN = {
  campaign_id: 1,
  name: "动量增强研究",
  status: "running",
  base_strategy_id: 5,
  base_version: 2,
};

const TRIAL = {
  trial_id: 101,
  campaign_id: 1,
  generation_id: 11,
  status: "scored",
  action_type: "patch_config",
  spec_hash: "abcdef1234567890abcdef",
  resolved_config_hash: "fedcba0987654321fedcba",
  config_schema_version: 3,
  defaulted_fields: ["selection.top_n"],
  error_code: null,
  error_detail: null,
  created_at: "2026-12-10T09:00:00+08:00",
  finished_at: "2026-12-10T09:30:00+08:00",
  resolved_config: {
    ...BASELINE,
    selection: { top_n: 30 },
  },
  metrics: [
    {
      metric_id: 1,
      window_name: "research",
      metrics: {
        sharpe_ratio: 1.4,
        annualized_return: 0.2,
        max_drawdown: -0.1,
        benchmark_return: 0.05,
        active_return: 0.15,
      },
      sample_n: 120,
      coverage: 0.98,
      psr: 0.97,
      dsr: 0.6,
      verdict: "ok",
    },
  ],
  artifacts: [
    {
      artifact_id: 9,
      kind: "trial_result",
      uri: "/srv/data/research/trials/trial_101/result.json",
      schema_version: "1",
      row_count: 2,
      content_hash: "h",
      bytes: 100,
    },
  ],
};

const REPORT = {
  campaign: CAMPAIGN,
  generations: [
    {
      generation_id: 11,
      generation_no: 2,
      status: "open",
      n_trial: 1,
      n_eff: 1.5,
      pbo: 0.4,
      n_eff_indeterminate: false,
      pbo_indeterminate: false,
      determinate: true,
    },
  ],
  generation: null,
  candidates: [
    {
      trial_id: 101,
      action_type: "patch_config",
      status: "scored",
      psr: 0.97,
      dsr: 0.6,
      sample_n: 120,
      coverage: 0.98,
      verdict: "ok",
      indeterminate: false,
      rank: 1,
      defaulted_fields: ["selection.top_n"],
      error_code: null,
      error_detail: null,
      metrics: {},
      window_name: "research",
    },
  ],
};

const DIAGNOSTICS = {
  trial: { trial_id: 101, status: "scored" },
  campaign_diagnostics: {
    campaign_id: 1,
    generation_id: 11,
    n_trial: 1,
    by_status: { scored: 1 },
    failures: [],
    defaulted_fields: { "selection.top_n": 1 },
    data_unavailable: { count: 0, trial_ids: [] },
    generated_at: "2026-12-12T10:00:00",
  },
};

const ARTIFACT = {
  nav: [
    { date: "2026-01-05", value: 1.0 },
    { date: "2026-01-06", value: 1.02 },
  ],
  daily_returns: [
    { date: "2026-01-05", value: 0.0 },
    { date: "2026-01-06", value: 0.02 },
  ],
  metrics: { sharpe_ratio: 1.4 },
};

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/lab/trials/101"]}>
      <Routes>
        <Route path="/lab/trials/:trialId" element={<LabTrialPage />} />
      </Routes>
    </MemoryRouter>
  );
}

describe("研究候选详情", () => {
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
    labTrial.mockResolvedValue(TRIAL);
    labCampaign.mockResolvedValue(CAMPAIGN);
    labCampaignReport.mockResolvedValue(REPORT);
    labTrialDiagnostics.mockResolvedValue(DIAGNOSTICS);
    api.get.mockImplementation(async (path) => {
      if (path === "/api/strategies/5") return { config: BASELINE };
      if (path === "/api/lab/trials/101/artifacts/9") return ARTIFACT;
      throw new Error(`unexpected path ${path}`);
    });
  });

  it("展示配置 diff、净值/日收益曲线、相对基线与产物下载", async () => {
    renderPage();

    expect(await screen.findByText("候选 #101")).toBeTruthy();
    expect(screen.getByText("门禁：通过")).toBeTruthy();
    expect(screen.getByText("以下字段使用了默认值")).toBeTruthy();
    expect(screen.getByText("净值曲线")).toBeTruthy();
    expect(screen.getByText("日收益曲线")).toBeTruthy();
    expect(screen.getAllByTestId("echart")).toHaveLength(2);
    expect(screen.getByText("基准收益")).toBeTruthy();
    expect(screen.getByText("5.00%")).toBeTruthy();
    expect(screen.getByText("15.00%")).toBeTruthy();
    expect(screen.getByText("1 处")).toBeTruthy();
    expect(screen.getAllByText("selection.top_n").length).toBeGreaterThan(0);
    expect(screen.getAllByText("20").length).toBeGreaterThan(0);
    expect(screen.getAllByText("30").length).toBeGreaterThan(0);
    const artifactLink = screen.getByRole("link", { name: /产物下载/ });
    expect(artifactLink.getAttribute("href")).toBe("/api/lab/trials/101/artifacts/9");
  });

  it("数据不可用候选显示原因且无产物时给出空态", async () => {
    labTrial.mockResolvedValue({
      ...TRIAL,
      status: "failed",
      error_code: "DATA_INSUFFICIENT",
      error_detail: "无 bar 数据",
      metrics: [],
      artifacts: [],
    });
    labCampaignReport.mockResolvedValue({
      ...REPORT,
      candidates: [],
    });
    renderPage();

    expect(await screen.findByText("数据不可用，候选未完成回测")).toBeTruthy();
    expect(screen.getByText("无 bar 数据")).toBeTruthy();
    expect(screen.getByText("该候选没有净值产物（回测未完成或失败）")).toBeTruthy();
    expect(screen.getByText("该候选没有日收益产物")).toBeTruthy();
  });

  it("基线配置取不到时提示无法对比", async () => {
    api.get.mockRejectedValue(new Error("策略不可读"));
    renderPage();

    expect(await screen.findByText("基线配置不可用")).toBeTruthy();
    expect(screen.getByText("策略不可读")).toBeTruthy();
  });
});
