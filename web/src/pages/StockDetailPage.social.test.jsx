// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const posts = vi.fn();
const topics = vi.fn();
const comments = vi.fn();

vi.mock("../api.js", () => ({
  api: { get: vi.fn(() => new Promise(() => {})), post: vi.fn(), patch: vi.fn(), del: vi.fn() },
  errorText: () => "",
  socialStockPosts: (...args) => posts(...args),
  socialStockTopics: (...args) => topics(...args),
  socialStockSignal: vi.fn(async () => ({ latest: null, items: [] })),
  socialPostComments: (...args) => comments(...args),
}));
vi.mock("../components/StockKLineChart.jsx", () => ({ default: () => <div>chart</div> }));
vi.mock("../components/EChart.jsx", () => ({ default: () => <div>echart</div> }));
vi.mock("../components/StockSearch.jsx", () => ({ default: () => <div>search</div> }));
vi.mock("../components/StockLhbBoard.jsx", () => ({ default: () => <div>lhb</div> }));

import StockDetailPage from "./StockDetailPage.jsx";

const POST = {
  platform: "ths",
  post_id: "2429308975",
  symbol: "603960.SH",
  title: "周五上午10点多给大家说快要来大阳线了",
  body: "周五上午10点多给大家说快要来大阳线了\n第二段正文也应该完整展示，不能被截断。",
  url: "https://t.10jqka.com.cn/post/2429308975",
  published_at: "2026-11-27T10:00:00+08:00",
  author_id: "U1",
  author_name: "重生之散户一哥",
  images: ["https://image.tgb.cn/img/2026/11/26/demo.jpg"],
  view_count: 100,
  reply_count: 153,
  useful_count: 5,
  hot_rank: 1,
};

describe("个股详情页的社区热议", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    window.ResizeObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
    posts.mockResolvedValue({ items: [POST] });
    topics.mockResolvedValue({
      items: [
        {
          platform: "ths",
          symbol: "603960.SH",
          topic_date: "2026-11-28",
          topic_type: "scene",
          title: "机器人社区",
          talk_num: 520,
          jump_url: "http://t.10jqka.com.cn/m/guba/603960/",
          extra: {},
        },
      ],
    });
    comments.mockResolvedValue({
      items: [{ id: 1, author_name: "小散", author_id: "U2", content: "同意，继续看好", published_at: null }],
    });
  });

  it("按路由股票代码展示作者名、全文、图片与评论", async () => {
    const { container } = render(
      <MemoryRouter initialEntries={["/stocks/603960.SH"]}>
        <Routes>
          <Route path="/stocks/:symbol" element={<StockDetailPage />} />
        </Routes>
      </MemoryRouter>
    );

    expect(await screen.findByText("周五上午10点多给大家说快要来大阳线了")).toBeTruthy();
    expect(await screen.findByText("重生之散户一哥")).toBeTruthy();
    expect(await screen.findByText(/第二段正文也应该完整展示/)).toBeTruthy();
    expect(container.querySelector('img[src*="_760w.png"]')).toBeTruthy();
    expect(posts).toHaveBeenCalledWith("603960.SH", { limit: 10, sort: "hot" });
    expect(await screen.findByText("热榜 #1")).toBeTruthy();
    expect(await screen.findByText("机器人社区")).toBeTruthy();

    fireEvent.click(await screen.findByText("查看评论（153）"));
    expect(await screen.findByText("同意，继续看好")).toBeTruthy();
  });
});
