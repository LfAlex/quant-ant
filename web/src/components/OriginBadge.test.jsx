// @vitest-environment jsdom
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import OriginBadge, { originBadgeText } from "./OriginBadge.jsx";

describe("OriginBadge 四种展示态", () => {
  it.each([
    ["AI 生成", "magenta"],
    ["AI 生成 · 人工已改", "purple"],
    ["人工策略 · AI 调整", "gold"],
    ["含 AI 因子", "cyan"],
  ])("原样渲染服务端文案：%s", (badge) => {
    render(<OriginBadge item={{ origin_badge: badge }} />);
    expect(screen.getByText(badge)).toBeTruthy();
  });

  it("无徽标（纯人工策略）不渲染", () => {
    const { container } = render(<OriginBadge item={{ origin_badge: null }} />);
    expect(container.textContent).toBe("");
    expect(originBadgeText({ origin_badge: null })).toBeNull();
  });

  it("前端不拼文案：缺 origin_badge 时不根据 origin 猜", () => {
    const { container } = render(<OriginBadge item={{ origin: "ai", last_editor: "ai" }} />);
    expect(container.textContent).toBe("");
  });

  it("溯源信息来自接口字段", () => {
    expect(
      originBadgeText({
        origin_badge: "AI 生成",
        ai: { campaign_id: 1024, trial_id: 3081 },
      }),
    ).toBe("AI 生成");
  });
});
