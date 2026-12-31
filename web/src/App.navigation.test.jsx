import { describe, expect, it } from "vitest";
import { navigationForPath } from "./App.jsx";

describe("侧边菜单高亮匹配", () => {
  it("市场量能页面高亮市场量能，而不是被 /market 前缀抢走", () => {
    expect(navigationForPath("/market-volume")).toMatchObject({
      selectedKey: "/market-volume",
      groupKey: "market",
      title: "市场量能",
    });
    expect(navigationForPath("/market")).toMatchObject({
      selectedKey: "/market",
      title: "市场分析",
    });
  });

  it("精确路由不受前缀影响（/tasks 与 /task 不互串）", () => {
    expect(navigationForPath("/tasks").title).toBe("执行中心");
    expect(navigationForPath("/workbench").title).toBe("任务配置");
  });

  it("个股详情不选中任何菜单项", () => {
    expect(navigationForPath("/stocks/002685.SZ")).toMatchObject({
      selectedKey: null,
      title: "个股详情",
    });
  });

  it("研究详情页高亮 AI 研究菜单并给出子页标题", () => {
    expect(navigationForPath("/lab/campaigns/3")).toMatchObject({
      selectedKey: "/lab",
      groupKey: "strategy",
      title: "项目详情",
    });
    expect(navigationForPath("/lab/trials/9")).toMatchObject({
      selectedKey: "/lab",
      title: "候选详情",
    });
  });

  it("发布中心独立高亮，不被 AI 研究详情规则吞掉", () => {
    expect(navigationForPath("/lab/publish")).toMatchObject({
      selectedKey: "/lab/publish",
      groupKey: "strategy",
      groupLabel: "策略研究",
      title: "发布中心",
    });
  });
});
