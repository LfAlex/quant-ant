// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

vi.mock("../components/MarketVolumePanel.jsx", () => ({
  default: ({ embedded }) => <div data-testid="volume-panel">{embedded ? "embedded" : "standalone"}</div>,
}));
vi.mock("../components/StockKLineChart.jsx", () => ({
  default: () => <div data-testid="index-kline" />,
}));
vi.mock("../components/EChart.jsx", () => ({ default: () => <div /> }));
vi.mock("../components/StockLink.jsx", () => ({ default: () => <span /> }));
vi.mock("../components/StockSearch.jsx", () => ({ default: () => <div /> }));
vi.mock("./StockDetailPage.jsx", () => ({ IntradayChart: () => <div /> }));
vi.mock("../api.js", () => ({
  api: {
    get: vi.fn(() => new Promise(() => {})),
    post: vi.fn(), patch: vi.fn(), del: vi.fn(),
  },
  errorText: () => "", compactParams: (params) => params,
}));
vi.mock("react-router-dom", () => ({
  useNavigate: () => vi.fn(),
  useSearchParams: () => [new URLSearchParams()],
}));

import { MarketBoard } from "./SignalsPage.jsx";

describe("大盘指数 / 市场量能切换容器", () => {
  it("两个面板进入页面即同时挂载，切 Tab 不卸载（预加载、切换零等待）", () => {
    render(<MarketBoard />);
    expect(screen.getByTestId("index-kline")).toBeTruthy();
    expect(screen.getByTestId("volume-panel")).toBeTruthy();
    expect(screen.getByTestId("volume-panel").textContent).toBe("embedded");

    fireEvent.click(screen.getByText("市场量能"));

    // 切换只是 CSS 可见性变化，两个面板仍挂载，不会重新请求数据
    expect(screen.getByTestId("index-kline")).toBeTruthy();
    expect(screen.getByTestId("volume-panel")).toBeTruthy();
  });
});
