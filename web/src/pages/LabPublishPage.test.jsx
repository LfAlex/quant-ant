// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api.js", () => ({
  errorText: (error) => String(error?.message || error),
  labCampaigns: vi.fn(),
  labCampaignReport: vi.fn(),
  labTrial: vi.fn(),
  labPublishPreview: vi.fn(),
  labPublishApproval: vi.fn(),
  labPublish: vi.fn(),
  labPublishes: vi.fn(),
  labRollback: vi.fn(),
}));

import {
  labCampaignReport,
  labCampaigns,
  labPublish,
  labPublishApproval,
  labPublishPreview,
  labPublishes,
  labRollback,
  labTrial,
} from "../api.js";
import LabPublishPage from "./LabPublishPage.jsx";

const CAMPAIGN = {
  campaign_id: 1,
  name: "动量增强研究",
  status: "converged",
};

const REPORT = {
  campaign: CAMPAIGN,
  candidates: [
    {
      trial_id: 101,
      action_type: "patch_config",
      status: "scored",
      verdict: "ok",
    },
  ],
};

const TRIAL = {
  trial_id: 101,
  campaign_id: 1,
  status: "scored",
  snapshot_id: 501,
};

const DIFF = [
  { path: "selection.top_n", change: "modified", before: 20, after: 30 },
  { path: "filters.min_score", change: "added", before: undefined, after: 0.5 },
];

const PREVIEW_OK = {
  snapshot_id: 501,
  trial_id: 101,
  strategy_name: "动量增强",
  mode: "normal",
  active_version: 2,
  rebased: false,
  replayed: false,
  snapshot_config_hash: "snapshot-hash-1234567890",
  candidate_config_hash: "candidate-hash-1234567890",
  final_config_hash: "final-hash-1234567890",
  diff: DIFF,
  blocking: [],
  warnings: [],
};

const APPROVAL = {
  approval_id: 7,
  approval_by: "alex",
  approval_mode: "degraded_single",
  approval_note: "发布动量增强",
};

const PUBLISH_RESULT = {
  publish_id: 3,
  strategy_id: 5,
  name: "动量增强",
  version: 3,
  previous_version: 2,
  config_hash: "final-hash-1234567890",
  previous_config_hash: "snapshot-hash-1234567890",
  mode: "normal",
  effective_from: "2026-12-15",
  approval_mode: "degraded_single",
  created: true,
  approval_id: 7,
};

const RECORD = {
  publish_id: 3,
  strategy_name: "动量增强",
  from_version: 2,
  to_version: 3,
  mode: "normal",
  from_config_hash: "snapshot-hash-1234567890",
  to_config_hash: "final-hash-1234567890",
  approval_by: "alex",
  approval_mode: "dual",
  approval_note: "双人复核通过",
  published_by: "alex",
  effective_from: "2026-12-15",
  published_at: "2026-12-12T10:00:00+08:00",
  status: "active",
  origin_badge: "AI 生成",
  ai: { campaign_id: 1, trial_id: 101 },
};

function mediaQuery({ desktop = true } = {}) {
  return vi.fn((query) => ({
    matches: desktop ? /min-width:\s*\d+px/.test(query) : false,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/lab/publish"]}>
      <Routes>
        <Route path="/lab/publish" element={<LabPublishPage />} />
      </Routes>
    </MemoryRouter>
  );
}

async function selectOption(container, index, text) {
  await waitFor(() => expect(container.querySelectorAll(".ant-select-selector")[index]).toBeTruthy());
  fireEvent.mouseDown(container.querySelectorAll(".ant-select-selector")[index]);
  const match = () => Array.from(document.querySelectorAll(".ant-select-item-option"))
    .find((el) => (el.getAttribute("title") || el.textContent).includes(text));
  await waitFor(() => expect(match(), `存在选项 ${text}`).toBeTruthy());
  fireEvent.click(match());
}

async function preparePreview(container, preview = PREVIEW_OK) {
  await screen.findByText("选择发布目标");
  selectOption(container, 0, "动量增强研究");
  await waitFor(() => expect(labCampaignReport).toHaveBeenCalledWith(1));
  await waitFor(() =>
    expect(
      container.querySelectorAll(".ant-select-selector")[1].closest(".ant-select")
        .classList.contains("ant-select-disabled")
    ).toBe(false)
  );
  selectOption(container, 1, "#101");
  await waitFor(() => expect(labTrial).toHaveBeenCalledWith(101));
  const trialButton = await screen.findByRole("button", { name: /试发布/ });
  await waitFor(() => expect(trialButton.disabled).toBe(false));
  labPublishPreview.mockResolvedValue(preview);
  fireEvent.click(trialButton);
  await waitFor(() =>
    expect(labPublishPreview).toHaveBeenCalledWith({
      snapshot_id: 501,
      trial_id: 101,
      mode: "normal",
    })
  );
}

describe("发布中心", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    window.matchMedia = mediaQuery();
    labCampaigns.mockResolvedValue({ items: [CAMPAIGN] });
    labCampaignReport.mockResolvedValue(REPORT);
    labTrial.mockResolvedValue(TRIAL);
    labPublishes.mockResolvedValue({ items: [] });
    labPublishApproval.mockResolvedValue(APPROVAL);
    labPublish.mockResolvedValue(PUBLISH_RESULT);
    labRollback.mockResolvedValue({ ...PUBLISH_RESULT, version: 4, mode: "rollback" });
  });

  it("回填缺失时显示因子及版本并阻止审批和提交", async () => {
    const { container } = renderPage();
    const message = "momentum_20 v2 回填未覆盖协议区间";
    await preparePreview(container, {
      ...PREVIEW_OK, blocking: [{ code: "BACKFILL_INCOMPLETE", message }],
    });
    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.getByRole("button", { name: /生成审批单/ }).disabled).toBe(true);
    expect(screen.getByRole("button", { name: /执行发布/ }).disabled).toBe(true);
  });

  it("试发布展示 diff 与阻断项，阻断时禁止审批和发布", async () => {
    const { container } = renderPage();
    await preparePreview(container, {
      ...PREVIEW_OK,
      blocking: [{ code: "HASH_MISMATCH", message: "候选配置 hash 与快照不一致" }],
      warnings: [{ code: "SHORT_SAMPLE", message: "样本区间偏短" }],
    });

    expect(await screen.findByText("阻断项（1）")).toBeTruthy();
    expect(screen.getByText("候选配置 hash 与快照不一致")).toBeTruthy();
    expect(screen.getByText("警告（1）")).toBeTruthy();
    expect(screen.getByText("样本区间偏短")).toBeTruthy();
    expect(screen.getAllByText("配置路径").length).toBeGreaterThan(0);
    expect(screen.getByText("selection.top_n")).toBeTruthy();
    expect(screen.getByText("修改")).toBeTruthy();
    expect(screen.getByText("（新增）")).toBeTruthy();
    expect(screen.getByText("filters.min_score")).toBeTruthy();
    expect(screen.getByText("v2")).toBeTruthy();
    expect(screen.getByRole("button", { name: /生成审批单/ }).disabled).toBe(true);
    expect(screen.getByRole("button", { name: /执行发布/ }).disabled).toBe(true);
  });

  it("审批单要求填写说明并勾选确认，发布前二次确认后提交完整参数", async () => {
    const { container } = renderPage();
    await preparePreview(container);

    fireEvent.click(await screen.findByRole("button", { name: /生成审批单/ }));
    expect(await screen.findByText("单人环境审批")).toBeTruthy();

    const modalOk = document.querySelector(".ant-modal-footer .ant-btn-primary");
    fireEvent.click(modalOk);
    expect(await screen.findByText("请填写审批说明")).toBeTruthy();
    expect(await screen.findByText("请勾选确认")).toBeTruthy();
    expect(labPublishApproval).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /执行发布/ }).disabled).toBe(true);

    fireEvent.change(document.querySelector("#approval_note"), {
      target: { value: "发布动量增强" },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(modalOk);
    await waitFor(() =>
      expect(labPublishApproval).toHaveBeenCalledWith({
        snapshot_id: 501,
        trial_id: 101,
        approval_note: "发布动量增强",
        confirm: true,
      })
    );

    expect(await screen.findByText("审批单 #7")).toBeTruthy();
    expect(screen.getByText("降级单人")).toBeTruthy();
    expect(screen.getByText("审批人：alex")).toBeTruthy();
    expect(screen.getByText("理由：发布动量增强")).toBeTruthy();

    const publishButton = screen.getByRole("button", { name: /执行发布/ });
    await waitFor(() => expect(publishButton.disabled).toBe(false));
    fireEvent.click(publishButton);
    expect(await screen.findByText("确认执行发布？")).toBeTruthy();
    fireEvent.click(document.querySelector(".ant-popconfirm-buttons .ant-btn-primary"));

    await waitFor(() =>
      expect(labPublish).toHaveBeenCalledWith({
        snapshot_id: 501,
        trial_id: 101,
        approval_id: 7,
        mode: "normal",
      })
    );
    expect(await within(container).findByText("已发布 动量增强 v3")).toBeTruthy();
    expect(labPublishes).toHaveBeenCalledTimes(2);
  });

  it("发布记录展示审批模式与来源徽标，回滚需理由并二次确认", async () => {
    labPublishes.mockResolvedValue({ items: [RECORD] });
    const { container } = renderPage();

    expect(await screen.findByText("发布记录（1）")).toBeTruthy();
    expect(screen.getByText("AI 生成")).toBeTruthy();
    expect(screen.getByText("v2")).toBeTruthy();
    expect(screen.getByText("v3")).toBeTruthy();
    expect(screen.getByText("双人")).toBeTruthy();
    expect(screen.getByText("双人复核通过")).toBeTruthy();
    expect(screen.getAllByText("alex").length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: /回滚到 v2/ }));
    expect(await screen.findByText("回滚策略版本")).toBeTruthy();
    expect(screen.getByText("将 动量增强 回滚到 v2")).toBeTruthy();

    fireEvent.click(document.querySelector(".ant-modal-footer .ant-btn-dangerous"));
    expect(await screen.findByText("请填写回滚理由")).toBeTruthy();
    expect(labRollback).not.toHaveBeenCalled();

    fireEvent.change(document.querySelector("#reason"), {
      target: { value: "线上回撤异常" },
    });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(document.querySelector(".ant-modal-footer .ant-btn-dangerous"));
    await waitFor(() =>
      expect(labRollback).toHaveBeenCalledWith({
        name: "动量增强",
        to_version: 2,
        reason: "线上回撤异常",
        confirm: true,
      })
    );
    expect(await within(container).findByText("已回滚，生成 v4")).toBeTruthy();
  });

  it("研究开关未开启时给出提示", async () => {
    labCampaigns.mockRejectedValue({ status: 503, message: "AI 研究未开启" });
    renderPage();

    expect(await screen.findByText("AI 研究未开启")).toBeTruthy();
    expect(
      screen.getByText("服务端总开关 QUANT_RESEARCH_AI_ENABLED 未开启，发布中心暂不可用。")
    ).toBeTruthy();
  });

  it("窄屏 diff 折叠为逐字段明细，展开后展示旧值新值", async () => {
    window.matchMedia = mediaQuery({ desktop: false });
    const { container } = renderPage();
    await preparePreview(container);

    expect(await screen.findByText("配置 diff")).toBeTruthy();
    expect(screen.queryByText("配置路径")).toBeNull();
    const headers = document.querySelectorAll(".publish-diff .ant-collapse-header");
    expect(headers.length).toBe(2);
    expect(headers[0].textContent).toContain("selection.top_n");
    fireEvent.click(headers[0]);
    expect(await screen.findByText("旧值")).toBeTruthy();
    expect(screen.getByText("新值")).toBeTruthy();
    expect(screen.getByText("30")).toBeTruthy();
  });
});
