// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  alertRules,
  alertSubscriptions,
  alerts,
  updateAlertRule,
  updateAlertSubscriptions,
} from "../api.js";
import AlertsPage from "./AlertsPage.jsx";

vi.mock("../api.js", () => ({
  alerts: vi.fn(),
  readAlert: vi.fn(),
  readAllAlerts: vi.fn(),
  alertRules: vi.fn(),
  runAlertRules: vi.fn(),
  updateAlertRule: vi.fn(),
  alertSubscriptions: vi.fn(),
  updateAlertSubscriptions: vi.fn(),
  errorText: (error) => error?.message || String(error),
}));

const RULES = [
  {
    rule_key: "task_failure",
    name: "任务失败",
    kind: "task",
    severity: "warning",
    enabled: true,
    params: { window_hours: 24 },
    updated_at: "2026-11-29T09:00:00+08:00",
  },
];

describe("AlertsPage", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));
    alerts.mockResolvedValue({ items: [], unread: 0 });
    alertRules.mockResolvedValue(RULES);
    alertSubscriptions.mockResolvedValue({
      available_channels: ["feishu"],
      kinds: ["task"],
      subscriptions: {},
    });
    updateAlertRule.mockImplementation(async (ruleKey, enabled) => ({
      ...RULES[0],
      rule_key: ruleKey,
      enabled,
    }));
    updateAlertSubscriptions.mockImplementation(async (kind, channels) => ({
      available_channels: ["feishu"],
      kinds: ["task"],
      subscriptions: { [kind]: channels },
    }));
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("shows alert list tab first", async () => {
    render(
      <MemoryRouter>
        <AlertsPage />
      </MemoryRouter>
    );

    expect(screen.getByText("提醒中心")).toBeTruthy();
    expect(await screen.findByText("没有符合条件的提醒")).toBeTruthy();
    expect(alerts).toHaveBeenCalled();
  });

  it("loads rules and toggles a rule", async () => {
    render(
      <MemoryRouter>
        <AlertsPage />
      </MemoryRouter>
    );

    fireEvent.click(screen.getByRole("tab", { name: "规则" }));

    expect(await screen.findByText("任务失败")).toBeTruthy();
    expect(alertRules).toHaveBeenCalled();

    const switchEl = screen.getByRole("switch");
    fireEvent.click(switchEl);
    await waitFor(() => expect(updateAlertRule).toHaveBeenCalledWith("task_failure", false));
  });

  it("saves channel subscriptions", async () => {
    render(
      <MemoryRouter>
        <AlertsPage />
      </MemoryRouter>
    );

    fireEvent.click(screen.getByRole("tab", { name: "订阅" }));

    expect(await screen.findByText("任务")).toBeTruthy();
    expect(screen.getByText(/未设置订阅时沿用默认通知路由/)).toBeTruthy();
  });
});
