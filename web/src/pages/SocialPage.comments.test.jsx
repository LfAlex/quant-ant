// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const hotPosts = vi.fn();
const comments = vi.fn();
const authors = vi.fn();

vi.mock("../api.js", () => ({
  errorText: () => "",
  api: {
    get: vi.fn(async () => [
      { symbol: "603960.SH", name: "克来机电", board: "沪市主板" },
    ]),
  },
  socialAuthors: (...args) => authors(...args),
  socialAuthorStocks: vi.fn(async () => ({ items: [] })),
  socialHotConcepts: vi.fn(async () => ({ items: [] })),
  socialHotPosts: (...args) => hotPosts(...args),
  socialHotStocks: vi.fn(async () => ({ items: [] })),
  socialRuns: vi.fn(async () => ({ status: "not_collected" })),
  socialSignals: vi.fn(async () => ({ date: null, items: [] })),
  socialPostComments: (...args) => comments(...args),
  socialWatchList: vi.fn(async () => ({ items: [] })),
  socialWatchAdd: vi.fn(async () => ({ item: {} })),
  socialWatchRemove: vi.fn(async () => ({ removed: true })),
  socialWatchCheck: vi.fn(async () => ({ task_id: 1 })),
}));

import SocialPage from "./SocialPage.jsx";

const HOT_POST = {
  platform: "ths",
  post_id: "2429308975",
  symbol: "603960.SH",
  title: "克来机电下周怎么看",
  body: "复盘一下克来机电\n机器人方向继续看好，也关注 688827",
  url: "https://t.10jqka.com.cn/post/2429308975",
  published_at: "2026-11-27T10:00:00+08:00",
  author_id: "U1",
  author_name: "龙头战法",
  view_count: 100,
  reply_count: 12,
  useful_count: 5,
  hot_rank: 1,
  heat: 146,
  tags: ["复盘"],
  stocks: [
    { symbol: "603960.SH", name: "克来机电" },
    { symbol: "688827.SH", name: "钶锐锶" },
  ],
};

describe("热门帖子列表", () => {
  afterEach(cleanup);

  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    hotPosts.mockResolvedValue({ items: [HOT_POST] });
    authors.mockResolvedValue({ items: [] });
    comments.mockResolvedValue({
      items: [
        {
          id: 1,
          author_name: "小散",
          author_id: "U2",
          content: "同意，继续看好",
          published_at: "2026-11-27T11:00:00+08:00",
        },
      ],
    });
  });

  it("按热度展示帖子，带复盘标签、涉及个股，并能展开评论", async () => {
    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );

    expect(await screen.findByText("热门帖子")).toBeTruthy();
    expect(await screen.findByText("热榜 #1")).toBeTruthy();
    const postTags = [...document.querySelectorAll(".social-post .ant-tag")].map(
      (node) => node.textContent.trim()
    );
    expect(postTags).toContain("复盘");
    expect(screen.getByText("热度 146")).toBeTruthy();
    expect(screen.getByText("涉及：")).toBeTruthy();
    expect(screen.getByText("克来机电")).toBeTruthy();
    expect(screen.getByText("钶锐锶")).toBeTruthy();
    expect(screen.getByText("龙头战法")).toBeTruthy();
    expect(hotPosts).toHaveBeenCalledWith({ limit: 100 });

    fireEvent.click(await screen.findByText("查看评论（12）"));

    expect(await screen.findByText("同意，继续看好")).toBeTruthy();
    expect(comments).toHaveBeenCalledWith("603960.SH", "2429308975", {
      platform: "ths",
      limit: 20,
    });
  });

  it("支持日期范围与标签查询，默认窗口回显后端返回值", async () => {
    hotPosts.mockClear();
    hotPosts.mockResolvedValue({
      items: [HOT_POST],
      since: "2026-11-27T00:00:00+08:00",
      until: "2026-12-04T15:00:00+08:00",
    });

    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );

    await screen.findByText("热门帖子");
    await waitFor(() => expect(hotPosts.mock.calls.length).toBeGreaterThanOrEqual(2));
    expect(hotPosts.mock.calls[0][0]).toEqual({ limit: 100 });
    const ranged = hotPosts.mock.calls[1][0];
    expect(ranged.limit).toBe(100);
    expect(ranged.since).toBeTruthy();
    expect(ranged.until).toBeTruthy();
    await waitFor(() => {
      const inputs = [...document.querySelectorAll(".ant-picker-input input")].map(
        (node) => node.value
      );
      expect(inputs).toContain("2026-11-27");
      expect(inputs).toContain("2026-12-04");
    });

    fireEvent.click(screen.getByRole("radio", { name: "复盘" }));
    await waitFor(() => {
      const last = hotPosts.mock.calls.at(-1)[0];
      expect(last.tag).toBe("复盘");
      expect(last.since).toBeTruthy();
    });
  });

  it("博主榜的博主名可以打开平台主页", async () => {
    authors.mockResolvedValue({
      items: [
        {
          platform: "taoguba",
          author_id: "790498",
          name: "pda9393",
          profile_url: "https://www.tgb.cn/blog/790498",
          latest_fans: null,
          score: 0.5,
          rank: 1,
          tier: "C",
          breadth_score: 0.4,
        },
      ],
    });

    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );

    const link = await screen.findByRole("link", { name: "pda9393" });
    expect(link.getAttribute("href")).toBe("https://www.tgb.cn/blog/790498");
    expect(link.getAttribute("target")).toBe("_blank");
  });
});
