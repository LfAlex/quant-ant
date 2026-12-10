// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const watchAdd = vi.fn();
const watchRemove = vi.fn();
const watchCheck = vi.fn();
const watchList = vi.fn();
const authors = vi.fn();

vi.mock("../api.js", () => ({
  errorText: (err) => String(err),
  socialAuthors: (...args) => authors(...args),
  socialAuthorDetail: vi.fn(async () => ({ author: null, posts: [] })),
  socialAuthorStocks: vi.fn(async () => ({ items: [] })),
  socialHotConcepts: vi.fn(async () => ({ items: [] })),
  socialHotPosts: vi.fn(async () => ({ items: [] })),
  socialHotStocks: vi.fn(async () => ({ items: [] })),
  socialRuns: vi.fn(async () => ({ status: "not_collected" })),
  socialStockHeat: vi.fn(async () => ({ items: [] })),
  socialStockPosts: vi.fn(async () => ({ items: [] })),
  socialStockTopics: vi.fn(async () => ({ items: [] })),
  socialSignals: vi.fn(async () => ({ date: null, items: [] })),
  socialPostComments: vi.fn(async () => ({ items: [] })),
  socialWatchAdd: (...args) => watchAdd(...args),
  socialWatchRemove: (...args) => watchRemove(...args),
  socialWatchCheck: (...args) => watchCheck(...args),
  socialWatchList: (...args) => watchList(...args),
}));

import SocialPage from "./SocialPage.jsx";

const AUTHOR = {
  platform: "taoguba",
  author_id: "a1",
  name: "名叫甲",
  profile_url: "https://www.tgb.cn/blog/a1",
  latest_fans: 100,
  score: 0.9,
  rank: 1,
  tier: "A",
  breadth_score: 0.5,
  watching: false,
};

const WATCH = {
  platform: "taoguba",
  author_id: "a1",
  author_name: "名叫甲",
  profile_url: "https://www.tgb.cn/blog/a1",
  baseline_at: "2026-11-29T10:00:00+08:00",
  last_checked_at: "2026-11-29T10:00:00+08:00",
  last_new_at: null,
  last_status: "ok",
  last_error: null,
};

describe("博主监听入口", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    authors.mockResolvedValue({ items: [AUTHOR] });
    watchList.mockResolvedValue({ items: [] });
    watchAdd.mockResolvedValue({ item: WATCH });
    watchRemove.mockResolvedValue({ removed: true });
    watchCheck.mockResolvedValue({ task_id: 9 });
  });

  it("从博主榜加入监听并带上主页地址", async () => {
    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );
    const button = await screen.findByRole("button", { name: /监\s*听/ });
    fireEvent.click(button);
    await waitFor(() =>
      expect(watchAdd).toHaveBeenCalledWith({
        platform: "taoguba",
        author_id: "a1",
        author_name: "名叫甲",
        profile_url: "https://www.tgb.cn/blog/a1",
      })
    );
  });

  it("博主榜默认按粉丝数排序，点列头可切换评分/广度", async () => {
    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );
    await waitFor(() =>
      expect(authors).toHaveBeenCalledWith({
        platform: "taoguba",
        limit: 50,
        sort: "fans",
        order: "desc",
      })
    );

    const header = async (text) =>
      (await screen.findAllByText(text)).find((node) => node.closest("th"));

    fireEvent.click(await header("评分"));
    await waitFor(() =>
      expect(authors).toHaveBeenLastCalledWith({
        platform: "taoguba",
        limit: 50,
        sort: "score",
        order: "desc",
      })
    );

    fireEvent.click(await header("命中广度"));
    await waitFor(() =>
      expect(authors).toHaveBeenLastCalledWith({
        platform: "taoguba",
        limit: 50,
        sort: "breadth",
        order: "desc",
      })
    );
  });

  it("监听卡可以立即检查并移除", async () => {
    watchList.mockResolvedValue({ items: [WATCH] });
    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );
    await waitFor(() =>
      expect(
        screen.getAllByRole("button", { name: /立即检查/ }).some((item) => !item.disabled)
      ).toBe(true)
    );
    const check = screen
      .getAllByRole("button", { name: /立即检查/ })
      .find((item) => !item.disabled);
    fireEvent.click(check);
    await waitFor(() => expect(watchCheck).toHaveBeenCalledTimes(1));

    fireEvent.click(await screen.findByRole("button", { name: /移\s*除/ }));
    await waitFor(() => expect(watchRemove).toHaveBeenCalledWith("taoguba", "a1"));
  });
});
