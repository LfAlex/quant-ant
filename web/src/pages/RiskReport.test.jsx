// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AttributionTable } from "./RiskReport.jsx";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("显示区间复利、模型状态和特质波动阈值", () => {
  vi.stubGlobal("matchMedia", () => ({
    matches: false, addListener: vi.fn(), removeListener: vi.fn(),
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
  }));
  const report = {
    version: 12, day: "2026-01-08", end: "2026-01-09", degraded: true,
    specific_volatility_ratio: 0.3, contributions: { total: -0.01 },
    daily: [{ day: "2026-01-08", total: 0.1 }, { day: "2026-01-09", total: -0.1 }],
  };
  const { rerender } = render(<AttributionTable report={report} />);
  expect(screen.getByText(/模型降级/)).toBeTruthy();
  expect(screen.getByText(/未低于 30%/)).toBeTruthy();
  expect(screen.getByText("-1.00%")).toBeTruthy();
  expect(screen.getByText("-10.00%")).toBeTruthy();
  rerender(<AttributionTable report={{ ...report, specific_volatility_ratio: null }} />);
  expect(screen.getByText(/样本不足/)).toBeTruthy();
});
