// @vitest-environment jsdom
import { describe, expect, it, afterEach } from "vitest";
import { render, screen, cleanup } from "@testing-library/react";
import { SeatScaleBar } from "./ReplayPage.jsx";

afterEach(cleanup);

describe("龙虎榜席位量级信息条", () => {
  it("未选席位时明确说明数据不含成交时间与价位、不标注买卖点", () => {
    render(<SeatScaleBar seat={null} totalAmount={1e9} />);
    expect(screen.getByText("点击下方任意席位，查看其当日金额量级")).toBeTruthy();
    expect(screen.getByText(/不含成交时间与价位/)).toBeTruthy();
    expect(screen.getByText(/分时图不标注席位买卖点/)).toBeTruthy();
  });

  it("单日榜展示买/卖/净额与占当日成交额比例", () => {
    render(
      <SeatScaleBar
        seat={{
          seat_name: "深股通专用",
          seat_tag: "北上资金",
          seat_tag_type: "northbound",
          reason_scope: "单日",
          buy_amount: 1e8,
          sell_amount: 5e7,
          net_amount: 5e7,
        }}
        totalAmount={1e9}
      />,
    );
    expect(screen.getByText("深股通专用")).toBeTruthy();
    expect(screen.getByText("北上资金")).toBeTruthy();
    expect(screen.getByText("单日")).toBeTruthy();
    expect(screen.getByText("占当日成交额")).toBeTruthy();
    expect(screen.getByText("15%")).toBeTruthy(); // (1e8 + 5e7) / 1e9
    expect(screen.queryByText(/占比不适用/)).toBeNull();
  });

  it("多日累计榜不给占比，提示区间合计无法对应单日分时", () => {
    render(
      <SeatScaleBar
        seat={{
          seat_name: "自然人",
          reason_scope: "多日累计",
          buy_amount: 1.04e10,
          sell_amount: 9.19e9,
          net_amount: 1.21e9,
        }}
        totalAmount={1.038e9}
      />,
    );
    expect(screen.getByText("多日累计")).toBeTruthy();
    expect(screen.queryByText("占当日成交额")).toBeNull();
    expect(screen.getByText(/区间合计/)).toBeTruthy();
    expect(screen.getByText(/占比不适用/)).toBeTruthy();
  });
});
