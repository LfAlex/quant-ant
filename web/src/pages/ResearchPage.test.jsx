// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(async () => []) },
  errorText: (error) => String(error?.message || error),
  researchArchives: vi.fn(async () => ({ items: [], count: 0, types: {} })),
  researchArchive: vi.fn(async () => null),
  archiveDecision: vi.fn(async () => ({ item: { archive_id: 1 }, created: true })),
  researchNotes: vi.fn(async () => ({ items: [], count: 0, tags: [] })),
  researchNoteCreate: vi.fn(async () => ({ note_id: 9 })),
  researchNoteUpdate: vi.fn(async () => ({ note_id: 1 })),
  researchNoteDelete: vi.fn(async () => undefined),
}));

import {
  researchArchive,
  researchArchives,
  researchNoteCreate,
  researchNotes,
} from "../api.js";
import ResearchPage from "./ResearchPage.jsx";

const NOTE = {
  note_id: 1,
  title: "龙头高位分歧的次日应对",
  body: "核心看竞价方向",
  excerpt: "核心看竞价方向",
  tags: ["复盘", "情绪"],
  archive_id: null,
  trade_date: "2026-11-27",
  symbol: "000001.SZ",
  stock_name: "平安银行",
  updated_at: "2026-11-27T16:10:00+08:00",
};

const ARCHIVE = {
  archive_id: 3,
  archive_type: "decision",
  type_label: "决策报告",
  trade_date: "2026-11-27",
  strategy_id: null,
  symbol: null,
  title: "2026-11-27 决策报告",
  summary: "个股卡 1 张 · 关注 1",
  content_hash: "abcdef0123456789",
  archived_at: "2026-11-27T16:00:00+08:00",
};

describe("研究笔记与档案", () => {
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
    researchNotes.mockResolvedValue({ items: [NOTE], count: 1, tags: ["复盘", "情绪"] });
    researchArchives.mockResolvedValue({
      items: [ARCHIVE],
      count: 1,
      types: { decision: "决策报告" },
    });
    researchArchive.mockResolvedValue({
      ...ARCHIVE,
      notes: [],
      payload: {
        trade_date: "2026-11-27",
        cards: [{ symbol: "000001.SZ", name: "平安银行", conclusion: "关注", close: 12.3 }],
      },
    });
    researchNoteCreate.mockResolvedValue({ note_id: 9 });
  });

  it("列出笔记并可新建", async () => {
    render(
      <MemoryRouter>
        <ResearchPage />
      </MemoryRouter>
    );

    expect(await screen.findByText("龙头高位分歧的次日应对")).toBeTruthy();
    expect(screen.getByText("平安银行")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /新建笔记/ }));
    fireEvent.change(await screen.findByPlaceholderText("例如：龙头高位分歧的次日应对"), {
      target: { value: "补记：分歧转一致" },
    });
    fireEvent.change(screen.getByPlaceholderText("记录结论、验证口径与后续观察点"), {
      target: { value: "次日低开缩量才是买点" },
    });
    fireEvent.click(screen.getByRole("button", { name: "保 存" }));

    await waitFor(() =>
      expect(researchNoteCreate).toHaveBeenCalledWith(
        expect.objectContaining({ title: "补记：分歧转一致", body: "次日低开缩量才是买点" })
      )
    );
  });

  it("档案详情展示个股卡并可从档案记笔记", async () => {
    render(
      <MemoryRouter>
        <ResearchPage />
      </MemoryRouter>
    );

    fireEvent.click(await screen.findByText("研究档案（1）"));
    fireEvent.click(await screen.findByRole("button", { name: "2026-11-27 决策报告" }));

    expect(await screen.findByText("个股卡（1）")).toBeTruthy();
    expect(screen.getAllByText("平安银行").length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: /为这份档案记一笔/ }));
    expect(await screen.findByText(/将关联档案：2026-11-27 决策报告/)).toBeTruthy();
  });
});
