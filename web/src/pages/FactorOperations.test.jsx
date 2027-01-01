// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { api } from "../api.js";
import FactorOperations, { canCommit } from "./FactorOperations.jsx";

vi.mock("../api.js", () => ({ api: { get: vi.fn(), post: vi.fn() }, errorText: String }));

describe("因子升级门禁", () => {
  const batch = { status: "ready", approval_by: "alice", n_ok: 1, n_target: 2, mode: "partial" };
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false, addListener: vi.fn(), removeListener: vi.fn(),
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
    }));
  });
  afterEach(() => cleanup());

  it("展开查看预演费用、失败原因与排除范围", async () => {
    api.post.mockResolvedValue({
      ...batch, rollout_id: 8, factor_name: "mom", from_version: 1, to_version: 2,
      scope: { excluded: [{ name: "锁定策略", reason: "PINNED" }], implicit: ["跟随策略"] },
      items: [{ item_id: 1, strategy_name: "测试策略", status: "preview_failed",
        skip_reason: "ROLLOUT_COST_INCREASED",
        gate_result: { version: 1, hash: "abc", review: { candidate: {
          fees: 234, total_return: 0.12, max_drawdown: -0.08, n_trades: 10,
        } } } }],
    });
    render(<FactorOperations />);
    fireEvent.change(screen.getByPlaceholderText("momentum_20"), { target: { value: "mom" } });
    fireEvent.click(screen.getByRole("button", { name: /预\s*演/ }));
    fireEvent.click(await screen.findByText(/测试策略/));
    expect(screen.getByText(/锁定策略/)).toBeTruthy();
    expect(screen.getByText(/跟随策略/)).toBeTruthy();
    expect(await screen.findByText("ROLLOUT_COST_INCREASED")).toBeTruthy();
    expect(screen.getByText(/费用 234/)).toBeTruthy();
  });

  it("展示覆盖、漂移、缺失日期以及暂停任务", async () => {
    api.get.mockResolvedValue({
      factor_name: "mom", drift_dates: ["2026-01-06"],
      coverage: { available_days: 1, expected_days: 3, coverage: 1 / 3,
        missing_dates: ["2026-01-06", "2026-01-07"] },
      jobs: [{ job_id: 11, status: "paused", progress: 0.5 }],
    });
    render(<FactorOperations backfill />);
    for (const [label, value] of [["因子名", "mom"], ["开始日期", "2026-01-05"], ["截止日期", "2026-01-07"]]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    fireEvent.click(screen.getByRole("button", { name: "刷新覆盖率" }));
    expect(await screen.findByText(/覆盖 1 \/ 3/)).toBeTruthy();
    expect(screen.getByText(/漂移日期：2026-01-06/)).toBeTruthy();
    fireEvent.click(screen.getByText("查看缺失交易日"));
    expect(await screen.findByText(/2026-01-06、2026-01-07/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /续\s*跑/ })).toBeTruthy();
  });
  it("仅允许批准后提交成功项", () => {
    expect(canCommit(batch)).toBe(true);
    expect(canCommit({ ...batch, approval_by: null })).toBe(false);
    expect(canCommit({ ...batch, status: "preview" })).toBe(false);
    expect(canCommit({ ...batch, n_ok: 0 })).toBe(false);
  });
  it("整批模式必须全部通过", () => {
    expect(canCommit({ ...batch, mode: "all_or_nothing" })).toBe(false);
    expect(canCommit({ ...batch, mode: "all_or_nothing", n_ok: 2 })).toBe(true);
  });
});
