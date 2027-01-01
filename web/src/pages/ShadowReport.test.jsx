// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { api } from "../api.js";
import ShadowReport from "./ShadowReport.jsx";

vi.mock("../api.js", () => ({ api: { get: vi.fn() }, errorText: String }));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("区分双臂费用贡献、费前差和偏离天数", async () => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
  }));
  api.get.mockResolvedValue({
    method: "published_shadow", aligned: true,
    promotion: { sessions: 2, process_passed: false, stage_passed: false, missing: ["real_tca"] },
    buckets: { above: 1, below: 0, within: 0, unavailable: 1 },
    cost_parameters: [{ cost_model: { version: "cost-a" } }, { cost_model: { version: "cost-b" } }],
    daily: [{ trade_date: "2026-01-06", delta: 0.03, alert: true, before_fee_delta: 0.04,
      fee_contribution: -0.01, baseline: { fees: 1 }, candidate: { fees: 4 } }],
  });
  render(<ShadowReport />);
  fireEvent.change(screen.getByLabelText("原策略 ID"), { target: { value: "1" } });
  fireEvent.change(screen.getByLabelText("候选策略 ID"), { target: { value: "2" } });
  fireEvent.click(screen.getByRole("button", { name: "对比模拟组合" }));
  expect(await screen.findByText(/发布后双臂模拟/)).toBeTruthy();
  expect(screen.getByText(/cost-a \/ cost-b/)).toBeTruthy();
  expect(screen.getByText(/领先超过 2% 的有 1 日/)).toBeTruthy();
  for (const text of ["3.00%", "4.00%", "-1.00%"]) expect(screen.getByText(text)).toBeTruthy();
});
