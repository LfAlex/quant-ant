import { describe, expect, it } from "vitest";
import { pickLhbBoard, pickLhbDate } from "./StockLhbBoard.jsx";
import {
  BUY_AMOUNT_COLOR, SELL_AMOUNT_COLOR, DRAWER_SEAT_COLUMNS, SELL_SEAT_COLUMNS,
} from "./lhbShared.jsx";

describe("个股龙虎榜历史日期默认值", () => {
  const dates = ["2026-11-27", "2026-10-15", "2026-09-03"];

  it("无指定日期时默认最近一次上榜", () => {
    expect(pickLhbDate(dates)).toBe("2026-11-27");
    expect(pickLhbDate(dates, null)).toBe("2026-11-27");
  });

  it("指定日期在历史中时优先展示该日（复盘页当前交易日下钻）", () => {
    expect(pickLhbDate(dates, "2026-10-15")).toBe("2026-10-15");
  });

  it("指定日期不在最近 N 次中时回退最近一次，不出现空白", () => {
    expect(pickLhbDate(dates, "2026-01-01")).toBe("2026-11-27");
  });

  it("无上榜记录时返回 null，页面展示空态", () => {
    expect(pickLhbDate([], "2026-11-27")).toBeNull();
    expect(pickLhbDate(undefined)).toBeNull();
  });
});

describe("个股龙虎榜同日多榜切换", () => {
  const boards = [
    { reason: "日换手率达到20%", reason_scope: "单日" },
    { reason: "连续三个交易日内，换手率累计达到20%的证券", reason_scope: "多日累计" },
  ];

  it("未选择时默认展示第一张榜（代表榜）", () => {
    expect(pickLhbBoard(boards, null)).toBe(boards[0]);
    expect(pickLhbBoard(boards)).toBe(boards[0]);
  });

  it("选中原因后切换到对应榜", () => {
    expect(pickLhbBoard(boards, boards[1].reason)).toBe(boards[1]);
  });

  it("原因不在当日榜中时回退第一张，不出现空白", () => {
    expect(pickLhbBoard(boards, "日涨幅偏离")).toBe(boards[0]);
    expect(pickLhbBoard([], "日换手率达到20%")).toBeNull();
  });
});

describe("个股龙虎榜席位表买卖金额", () => {
  const fields = (columns) => columns.map((col) => col.dataIndex);
  const col = (columns, field) => columns.find((item) => item.dataIndex === field);

  it("买入席位买入额在前，卖出席位卖出额在前，净买额始终在最后", () => {
    expect(fields(DRAWER_SEAT_COLUMNS)).toEqual([
      "seat_name", "category", "seat_tag", "reason_scope",
      "buy_amount", "sell_amount", "net_amount",
    ]);
    expect(fields(SELL_SEAT_COLUMNS)).toEqual([
      "seat_name", "category", "seat_tag", "reason_scope",
      "sell_amount", "buy_amount", "net_amount",
    ]);
  });

  it("买入金额固定显示红色，卖出金额固定显示绿色", () => {
    for (const columns of [DRAWER_SEAT_COLUMNS, SELL_SEAT_COLUMNS]) {
      const buy = col(columns, "buy_amount").render(100000000);
      const sell = col(columns, "sell_amount").render(50000000);
      expect(buy.props.style.color).toBe(BUY_AMOUNT_COLOR);
      expect(sell.props.style.color).toBe(SELL_AMOUNT_COLOR);
      expect(buy.props.children).toBe("1.00 亿");
      expect(sell.props.children).toBe("0.50 亿");
    }
  });
});
