import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SRC_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (relative) => fs.readFileSync(path.join(SRC_DIR, relative), "utf8");

describe("全站个股名称列表均可下钻 K 线", () => {
  it("所有显示个股名称的列表都使用 StockLink / 全局下钻", () => {
    const checks = [
      ["pages/SocialPage.jsx", /title: "名称"[^\n]*StockLink/],
      ["pages/SocialPage.jsx", /title: "股票"[^\n]*StockLink/],
      ["pages/MarketPage.jsx", /title: "ETF"[^\n]*StockLink/],
      ["pages/KlineTrainingPage.jsx", /title: "股票"[^\n]*StockLink/],
      ["pages/WorkbenchPage.jsx", /onClick=\{\(\) => drawer\?\.openStockDrawer/],
    ];
    for (const [file, pattern] of checks) {
      expect(read(file), `${file} 缺少下钻入口 ${pattern}`).toMatch(pattern);
    }
  });

  it("全局 Provider 挂在 App 根，抽屉提供「查看详情」跳转", () => {
    expect(read("App.jsx")).toContain("<StockDrawerProvider>");
    const drawer = read("components/StockKLineDrawer.jsx");
    expect(drawer).toContain("查看详情");
    expect(drawer).toContain("navigate(`/stocks/");
    expect(drawer).toContain("StockLhbBoard");
  });

  it("龙虎榜下钻带日期行 Tab 且默认最近一次上榜", () => {
    const board = read("components/StockLhbBoard.jsx");
    expect(board).toContain("lhb-history");
    expect(board).toContain("lhb-date-tabs");
    expect(board).toContain("pickLhbDate(data?.dates || [], initialDate)");
    expect(board).toContain("默认最近一次");
    expect(read("pages/ReplayPage.jsx")).toContain('initialTab: "lhb"');
  });

  it("个股详情页有龙虎榜按钮，展示该股历史上榜信息", () => {
    const detail = read("pages/StockDetailPage.jsx");
    expect(detail).toContain(">龙虎榜</Button>");
    expect(detail).toContain("<StockLhbBoard");
    expect(detail).toContain("compact");
  });

  it("复盘归因加载走前后端双层缓存，并提供强制刷新入口", () => {
    const replay = read("pages/ReplayPage.jsx");
    expect(replay).toContain("../replayCache.js");
    expect(replay).toContain("cachedReplay(day)");
    expect(replay).toContain("replayInFlight(day)");
    expect(replay).toContain("load(tradeDate, true)");
    expect(read("components/StockKLineDrawer.jsx")).toContain("StockLhbBoard");
  });
});
