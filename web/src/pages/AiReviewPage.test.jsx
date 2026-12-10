// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(async () => []) },
  errorText: (error) => String(error?.message || error),
  llmModelComparison: vi.fn(async () => ({ days: 30, models: [], prompts: [] })),
  llmFeedbackList: vi.fn(async () => ({ items: [], count: 0 })),
  llmFeedbackCreate: vi.fn(async () => ({ analysis_id: 7, verdict: "useful" })),
  llmFeedbackDelete: vi.fn(async () => undefined),
}));

import {
  llmFeedbackDelete,
  llmFeedbackList,
  llmModelComparison,
} from "../api.js";
import AiReviewPage from "./AiReviewPage.jsx";

const MODEL = {
  key: "m1",
  model: "m1",
  prompt_hash: "p1",
  analyses: 4,
  ok: 3,
  errors: 1,
  fallback: 0,
  prompt_versions: 1,
  ok_rate: 0.75,
  claim_checks: 4,
  claim_bad: 1,
  claim_pass_rate: 0.75,
  outcome_settled: 2,
  outcome_hits: 1,
  hit_rate: 0.5,
  feedback_total: 2,
  feedback_useful: 1,
  useful_rate: 0.5,
  avg_latency_ms: 1500,
  tokens: 900,
  last_at: "2026-11-27T16:00:00+08:00",
};

const FEEDBACK = {
  analysis_id: 7,
  verdict: "useful",
  note: "依据充分",
  trade_date: "2026-11-27",
  symbol: "000001.SZ",
  model: "m1",
  status: "ok",
  conclusion: "关注",
  created_at: "2026-11-27T16:00:00+08:00",
  updated_at: "2026-11-27T16:05:00+08:00",
};

describe("AI 反馈与模型对比", () => {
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
    llmModelComparison.mockResolvedValue({ days: 30, models: [MODEL], prompts: [MODEL] });
    llmFeedbackList.mockResolvedValue({ items: [FEEDBACK], count: 1 });
    llmFeedbackDelete.mockResolvedValue(undefined);
  });

  it("展示模型对比指标与 Prompt 版本", async () => {
    render(
      <MemoryRouter>
        <AiReviewPage />
      </MemoryRouter>
    );

    expect(await screen.findByText("按模型")).toBeTruthy();
    expect(screen.getByText("按模型 · Prompt 版本")).toBeTruthy();
    expect(screen.getAllByText("75.0%").length).toBeGreaterThan(0);
    expect(screen.getAllByText("1500 ms").length).toBeGreaterThan(0);
    expect(llmModelComparison).toHaveBeenCalledWith({ days: 30 });
  });

  it("人工反馈列表可撤销", async () => {
    render(
      <MemoryRouter>
        <AiReviewPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByText("人工反馈"));
    expect(await screen.findByText("依据充分")).toBeTruthy();
    expect(screen.getByText("关注")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "撤 销" }));

    await waitFor(() => expect(llmFeedbackDelete).toHaveBeenCalledWith(7));
    await waitFor(() => expect(screen.queryByText("依据充分")).toBeNull());
  });
});
