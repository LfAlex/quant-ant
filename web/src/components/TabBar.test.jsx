// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import {
  canAccessPath, stockTabLabel, trainingSessionIdOf, upsertTab, useAppTabs,
} from "./TabBar.jsx";
import { api } from "../api.js";

vi.mock("../api.js", () => ({ api: { get: vi.fn(() => Promise.resolve([])) } }));

const MENUS = new Set(["/brief", "/signals", "/kline-training", "/backtest", "/admin/users"]);
const MENU_LIST = [
  { path: "/signals", label: "选股榜单" },
  { path: "/kline-training", label: "K 线训练" },
];

describe("canAccessPath", () => {
  it("菜单路径直接放行", () => {
    expect(canAccessPath("/signals", MENUS)).toBe(true);
    expect(canAccessPath("/admin/users", MENUS)).toBe(true);
  });

  it("详情子路由跟随对应菜单权限", () => {
    expect(canAccessPath("/kline-training/42", MENUS)).toBe(true);
    expect(canAccessPath("/backtest/11", MENUS)).toBe(true);
    expect(canAccessPath("/stocks/600519.SH", MENUS)).toBe(true);
  });

  it("研究项目与候选详情跟随 /lab 菜单权限", () => {
    const menus = new Set([...MENUS, "/lab"]);
    expect(canAccessPath("/lab/campaigns/3", menus)).toBe(true);
    expect(canAccessPath("/lab/trials/9", menus)).toBe(true);
    expect(canAccessPath("/lab/campaigns/3", MENUS)).toBe(false);
  });

  it("未分配的菜单拒绝", () => {
    expect(canAccessPath("/tasks", MENUS)).toBe(false);
    expect(canAccessPath("/admin/roles", MENUS)).toBe(false);
    expect(canAccessPath("/kline-training/42", new Set(["/signals"]))).toBe(false);
  });

  it("同前缀的其他页面不随父路径放行", () => {
    expect(canAccessPath("/market-volume", new Set(["/market"]))).toBe(false);
    expect(canAccessPath("/market-volume", new Set(["/market", "/market-volume"]))).toBe(true);
  });
});

describe("训练标签唯一", () => {
  it("训练中切换到回放时原地替换，不新增重复标签", () => {
    const tabs = [
      { key: "/signals", label: "选股榜单" },
      { key: "/kline-training/s1", label: "K 线训练局" },
    ];
    const next = upsertTab(tabs, "/kline-training/replay/s1", MENU_LIST);
    expect(next).toHaveLength(2);
    expect(next[1]).toEqual({ key: "/kline-training/replay/s1", label: "训练回放" });
  });

  it("回放切回训练中也只保留一个标签", () => {
    const tabs = [{ key: "/kline-training/replay/s1", label: "训练回放" }];
    const next = upsertTab(tabs, "/kline-training/s1", MENU_LIST);
    expect(next).toEqual([{ key: "/kline-training/s1", label: "K 线训练局" }]);
  });

  it("不同会话的训练标签互不影响", () => {
    const tabs = [{ key: "/kline-training/replay/s1", label: "训练回放" }];
    const next = upsertTab(tabs, "/kline-training/s2", MENU_LIST);
    expect(next.map((tab) => tab.key)).toEqual(["/kline-training/replay/s1", "/kline-training/s2"]);
  });

  it("同一路径重复打开只保留一个标签", () => {
    const tabs = [{ key: "/kline-training/s1", label: "K 线训练局" }];
    expect(upsertTab(tabs, "/kline-training/s1", MENU_LIST)).toBe(tabs);
  });

  it("解析会话 id 区分训练局与回放", () => {
    expect(trainingSessionIdOf("/kline-training/s1")).toBe("s1");
    expect(trainingSessionIdOf("/kline-training/replay/s1")).toBe("s1");
    expect(trainingSessionIdOf("/kline-training")).toBe("");
    expect(trainingSessionIdOf("/signals")).toBe("");
  });

  it("历史遗留的重复训练标签在加载时合并为一个", async () => {
    window.localStorage.setItem("quant-ant:tabs:legacy-dupe", JSON.stringify([
      { key: "/signals", label: "选股榜单" },
      { key: "/kline-training/s9", label: "K 线训练局" },
      { key: "/kline-training/replay/s9", label: "训练回放" },
    ]));
    const wrapper = ({ children }) => (
      <MemoryRouter initialEntries={["/signals"]}>{children}</MemoryRouter>
    );
    const { result } = renderHook(
      () => useAppTabs({ user: { user_id: "legacy-dupe" }, menus: MENU_LIST }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.tabs).toHaveLength(2));
    expect(result.current.tabs.map((tab) => tab.key)).toEqual([
      "/signals",
      "/kline-training/replay/s9",
    ]);
  });
});

describe("个股标签中文名", () => {
  it("有名称时展示 名称(代码)", () => {
    expect(stockTabLabel("688101.SH", "三达膜")).toBe("三达膜(688101.SH)");
    expect(stockTabLabel("688101.SH", "")).toBe("个股 688101.SH");
  });

  it("打开个股详情后异步补上中文名", async () => {
    api.get.mockImplementation(() => Promise.resolve([{ symbol: "688101.SH", name: "三达膜" }]));
    const wrapper = ({ children }) => (
      <MemoryRouter initialEntries={["/stocks/688101.SH"]}>{children}</MemoryRouter>
    );
    const { result } = renderHook(
      () => useAppTabs({ user: { user_id: "stock-tab-test" }, menus: MENU_LIST }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.tabs).toHaveLength(1));
    expect(result.current.tabs[0].key).toBe("/stocks/688101.SH");
    await waitFor(() => expect(result.current.tabs[0].label).toBe("三达膜(688101.SH)"));
  });
});
