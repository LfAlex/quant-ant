// @vitest-environment jsdom
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const chartProps = vi.hoisted(() => ({ latest: null }));

vi.mock("../api.js", () => ({
  api: { get: vi.fn(() => new Promise(() => {})), post: vi.fn(), del: vi.fn() },
  errorText: () => "",
  socialStockPosts: vi.fn(async () => ({ items: [] })),
  socialStockTopics: vi.fn(async () => ({ items: [] })),
  socialStockSignal: vi.fn(async () => ({ latest: null })),
  socialPostComments: vi.fn(async () => ({ items: [] })),
}));
vi.mock("../components/StockKLineChart.jsx", () => ({
  default: (props) => {
    chartProps.latest = props;
    return <div data-testid="stock-kline" />;
  },
}));
vi.mock("../components/EChart.jsx", () => ({ default: () => <div>echart</div> }));
vi.mock("../components/StockSearch.jsx", () => ({ default: () => <div>search</div> }));
vi.mock("../components/StockLhbBoard.jsx", () => ({ default: () => <div>lhb</div> }));

import StockDetailPage from "./StockDetailPage.jsx";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

beforeEach(() => {
  chartProps.latest = null;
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
});

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/stocks/600000.SH"]}>
      <Routes>
        <Route path="/stocks/:symbol" element={<StockDetailPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("个股 K 线专注模式", () => {
  it("进入后铺满视口并隐藏其他卡片，行情图表仍可画图", async () => {
    const user = userEvent.setup();
    const { container } = renderPage();
    await screen.findByTestId("stock-kline");

    expect(chartProps.latest.enableDrawing).toBe(true);
    expect(chartProps.latest.fillHeight).toBe(false);

    await user.click(screen.getByRole("button", { name: /专注模式/ }));

    const root = container.querySelector(".page-stack");
    expect(root.classList.contains("stock-focus")).toBe(true);
    const chartCard = screen.getByText("行情图表").closest(".ant-card");
    expect(chartCard.classList.contains("stock-chart-card")).toBe(true);
    const watchCard = screen.getByText("加入自选").closest(".ant-card");
    expect(watchCard.classList.contains("hide-in-focus")).toBe(true);
    expect(screen.getByRole("button", { name: /退出专注/ })).toBeTruthy();
    expect(chartProps.latest.fillHeight).toBe(true);
  });

  it("按钮或 Esc 都能退出专注模式并恢复卡片高度", async () => {
    const user = userEvent.setup();
    const { container } = renderPage();
    await screen.findByTestId("stock-kline");
    const root = container.querySelector(".page-stack");

    await user.click(screen.getByRole("button", { name: /专注模式/ }));
    expect(root.classList.contains("stock-focus")).toBe(true);
    await user.click(screen.getByRole("button", { name: /退出专注/ }));
    expect(root.classList.contains("stock-focus")).toBe(false);
    expect(chartProps.latest.fillHeight).toBe(false);

    await user.click(screen.getByRole("button", { name: /专注模式/ }));
    expect(root.classList.contains("stock-focus")).toBe(true);
    await user.keyboard("{Escape}");
    expect(root.classList.contains("stock-focus")).toBe(false);
  });
});
