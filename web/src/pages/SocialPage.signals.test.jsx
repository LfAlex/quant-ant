// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const signals = vi.fn();

vi.mock("../api.js", () => ({
  errorText: (err) => String(err),
  socialAuthors: vi.fn(async () => ({ items: [] })),
  socialAuthorDetail: vi.fn(async () => ({ author: null, posts: [] })),
  socialAuthorStocks: vi.fn(async () => ({ items: [] })),
  socialHotConcepts: vi.fn(async () => ({ items: [] })),
  socialHotPosts: vi.fn(async () => ({ items: [] })),
  socialHotStocks: vi.fn(async () => ({ items: [] })),
  socialRuns: vi.fn(async () => ({ status: "not_collected" })),
  socialStockHeat: vi.fn(async () => ({ items: [] })),
  socialStockPosts: vi.fn(async () => ({ items: [] })),
  socialStockTopics: vi.fn(async () => ({ items: [] })),
  socialStockSignal: vi.fn(async () => ({ latest: null, items: [] })),
  socialPostComments: vi.fn(async () => ({ items: [] })),
  socialSignals: (...args) => signals(...args),
  socialWatchList: vi.fn(async () => ({ items: [] })),
  socialWatchAdd: vi.fn(async () => ({ item: {} })),
  socialWatchRemove: vi.fn(async () => ({ removed: true })),
  socialWatchCheck: vi.fn(async () => ({ task_id: 1 })),
}));

import SocialPage from "./SocialPage.jsx";

const SIGNAL = {
  trade_date: "2026-11-27",
  symbol: "603960.SH",
  name: "克来机电",
  posts: 5,
  authors: 3,
  views: 12000,
  replies: 40,
  heat: 23.6,
  heat_change: 1.62,
  heat_z: null,
  pct_rank: 1,
  surge: true,
};

describe("个股热度信号", () => {
  afterEach(() => cleanup());

  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    signals.mockResolvedValue({ date: "2026-11-27", items: [SIGNAL], count: 1 });
  });

  it("展示热度榜并标出异动与环比", async () => {
    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );

    expect(await screen.findByText("个股热度信号")).toBeTruthy();
    expect(await screen.findByText("克来机电")).toBeTruthy();
    expect(await screen.findByText("热度异动")).toBeTruthy();
    expect(await screen.findByText("+162%")).toBeTruthy();
    expect(await screen.findByDisplayValue("2026-11-27")).toBeTruthy();
  });

  it("切到只看异动时带上 surge 参数", async () => {
    render(
      <MemoryRouter>
        <SocialPage />
      </MemoryRouter>
    );

    await screen.findByDisplayValue("2026-11-27");
    fireEvent.click(await screen.findByText("只看异动"));
    await waitFor(() =>
      expect(signals).toHaveBeenLastCalledWith({
        limit: 30,
        surge: true,
        date: "2026-11-27",
      })
    );
  });
});
