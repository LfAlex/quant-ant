import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it } from "vitest";
import StockDetailPage, {
  buildIntradayOption, crosshairTradeDate, FinancialPanel, IntradayChart,
} from "./StockDetailPage.jsx";

const points = [
  { time: "09:30", close: 10, volume: 100, amount: 1000 },
  { time: "09:31", close: 10.2, volume: 200, amount: 2040 },
];

describe("buildIntradayOption", () => {
  it("aligns price, percent and volume axes on separate grids with linked axis pointers", () => {
    const option = buildIntradayOption(points, 9.9);

    expect(option.axisPointer.link).toEqual([{ xAxisIndex: "all" }]);
    expect(option.xAxis.map((axis) => axis.gridIndex)).toEqual([0, 1]);
    expect(option.yAxis.map((axis) => axis.gridIndex)).toEqual([0, 0, 1]);
    expect(option.yAxis.map((axis) => axis.position)).toEqual(["left", "right", undefined]);
    expect(option.xAxis[0].data).toEqual(option.xAxis[1].data);
    expect(option.xAxis[0].boundaryGap).toBe(false);
    expect(option.xAxis[1].boundaryGap).toBe(false);
    expect(option.grid[0].left).toBe(option.grid[1].left);
    expect(option.grid[0].right).toBe(option.grid[1].right);
    expect(option.series.map((series) => [series.xAxisIndex, series.yAxisIndex])).toEqual([
      [0, 0], [0, 0], [1, 2],
    ]);
  });

  it("keeps the previous close zero mark line and price/average/volume series", () => {
    const option = buildIntradayOption(points, 9.9);
    expect(option.series.map((series) => series.name)).toEqual(["价格", "均价", "成交量"]);
    expect(option.series[0].markLine.data).toEqual([{
      yAxis: 9.9,
      label: { formatter: "昨收 / 0%", position: "insideEndTop" },
      lineStyle: { color: "#8c8c8c", type: "dashed" },
    }]);
    expect(option.series[0].markLine.label).toBeUndefined();
    expect(option.series[1].data[0]).toBe(10);
    expect(option.series[1].data[1]).toBeCloseTo(3040 / 300, 10);
  });

  it("uses the largest price or average deviation for symmetric price and percent axes", () => {
    const option = buildIntradayOption([
      { time: "09:30", close: 10, volume: 0, amount: 0 },
      { time: "09:31", close: 11, volume: 100, amount: 1100 },
      { time: "09:32", close: 9, volume: 100, amount: 900 },
    ], 10);

    expect(option.series[1].data).toEqual([null, 11, 10]);
    expect(option.yAxis[0].min).toBeCloseTo(8.85, 10);
    expect(option.yAxis[0].max).toBeCloseTo(11.15, 10);
    expect(option.yAxis[1].min).toBeCloseTo(-11.5, 10);
    expect(option.yAxis[1].max).toBeCloseTo(11.5, 10);
    expect(option.yAxis[1].axisLabel.formatter(0)).toBe("0.00%");
  });

  it.each([
    ["一字涨停", 11],
    ["一字跌停", 9],
  ])("%s 时价格线不贴住坐标轴边缘", (_label, limitPrice) => {
    const option = buildIntradayOption([
      { time: "09:30", close: limitPrice, volume: 100, amount: limitPrice * 100 },
      { time: "15:00", close: limitPrice, volume: 100, amount: limitPrice * 100 },
    ], 10);

    const { min, max } = option.yAxis[0];
    expect(limitPrice - min).toBeGreaterThan(0);
    expect(max - limitPrice).toBeGreaterThan(0);
    expect(max - min).toBeCloseTo(2.3, 10);
  });

  it("formats axis tick labels to two decimals", () => {
    const option = buildIntradayOption(points, 9.9);
    expect(option.yAxis[0].axisLabel.formatter(9.899999999999999)).toBe("9.90");
    expect(option.yAxis[1].axisLabel.formatter(1.388888888888884)).toBe("1.39%");
  });

  it("keeps a non-zero symmetric margin when all values equal the previous close", () => {
    const option = buildIntradayOption([
      { time: "09:30", close: 10, volume: 100, amount: 1000 },
    ], 10);

    expect(option.yAxis[0].min).toBeCloseTo(9.9, 10);
    expect(option.yAxis[0].max).toBeCloseTo(10.1, 10);
    expect(option.yAxis[1].min).toBe(-1);
    expect(option.yAxis[1].max).toBe(1);
  });

  it("shows all tooltip fields and a dash for the zero-volume opening average", () => {
    const option = buildIntradayOption([
      { time: "09:30", close: 10, volume: 0, amount: 0 },
      { time: "09:31", close: 11, volume: 100, amount: 1100 },
    ], 10);

    expect(option.tooltip.formatter([{ dataIndex: 0, axisValue: "09:30" }])).toBe(
      "时间：09:30<br/>价格：10.00<br/>均价：-<br/>涨跌幅：0.00%<br/>成交量：0<br/>成交额：0.00",
    );
    expect(option.tooltip.formatter([{ dataIndex: 1, axisValue: "09:31" }])).toContain(
      "均价：11.00<br/>涨跌幅：+10.00%<br/>成交量：100<br/>成交额：1100.00",
    );
  });

  it.each([undefined, null, 0, -1, "invalid"])(
    "hides percent axes without NaN or Infinity for invalid previous close %s",
    (previousClose) => {
      const option = buildIntradayOption(points, previousClose);
      expect(option.yAxis[1].show).toBe(false);
      expect(option.series[0].markLine).toBeUndefined();
      expect([option.yAxis[0].min, option.yAxis[0].max, option.yAxis[1].min, option.yAxis[1].max])
        .toEqual([undefined, undefined, undefined, undefined]);
      expect(option.series[1].data.every((value) => Number.isFinite(value))).toBe(true);
      expect(option.tooltip.formatter([{ dataIndex: 0 }])).toContain("涨跌幅：-");
    },
  );

  it("keeps empty points finite when a previous close exists", () => {
    const option = buildIntradayOption([], 10);
    expect([option.yAxis[0].min, option.yAxis[0].max, option.yAxis[1].min, option.yAxis[1].max]
      .every(Number.isFinite)).toBe(true);
  });
});

describe("IntradayChart", () => {
  it("shows the latest price and percent change in red for gains and green for losses", () => {
    const payload = {
      points, previous_close: 9.9, trade_date: "2026-11-20", source: "测试",
    };
    const gaining = renderToString(createElement(IntradayChart, { payload, loading: false, error: null }));
    expect(gaining).toContain("最新价");
    expect(gaining).toContain("10.20");
    expect(gaining).toContain("最新涨跌幅");
    expect(gaining).toContain("+3.03%");
    expect(gaining).toContain("#d9363e");

    const losing = renderToString(createElement(IntradayChart, {
      payload: { ...payload, previous_close: 10.3 }, loading: false, error: null,
    }));
    expect(losing).toContain("-0.97%");
    expect(losing).toContain("#159a75");
  });
});

describe("FinancialPanel", () => {
  it("shows sector tags, company fields, source and expandable long-form sections", () => {
    const html = renderToString(createElement(FinancialPanel, {
      payload: {
        profile: { name: "浦发银行", symbol: "600000.SH", exchange: "SSE", board: "主板" },
        sectors: {
          market_board: "沪市主板",
          sw_industry: { code: "801780", name: "银行", parent_name: "银行" },
          em_industry: { code: "BK0475", name: "银行", snap_date: "2026-11-27" },
          concept_snap_date: "2026-11-21",
          concepts: ["沪股通", "证金持股"],
        },
        company: {
          full_name: "上海浦东发展银行股份有限公司",
          legal_representative: "张法人代表",
          chairman: "张董事长",
          general_manager: "潘总经理",
          secretary: null,
          phone: "021-61618888",
          email: "ir@spdb.com.cn",
          website: "www.spdb.com.cn",
          registered_address: "上海市中山东一路12号",
          main_business: "吸收公众存款、发放贷款",
          business_scope: "经批准的银行业务",
          introduction: "全国性股份制商业银行",
          source: "巨潮资讯、同花顺",
          fetched_at: "2026-11-22T08:00:00+08:00",
        },
        warnings: [],
        reports: [],
      },
    }));

    for (const text of [
      "板块归属", "沪市主板", "银行（银行） 801780", "银行 BK0475",
      "2026-11-21", "沪股通", "证金持股",
      "公司资料", "上海浦东发展银行股份有限公司", "张法人代表", "张董事长", "潘总经理",
      "021-61618888", "ir@spdb.com.cn", "www.spdb.com.cn", "上海市中山东一路12号",
      "主营业务", "吸收公众存款、发放贷款", "经营范围", "经批准的银行业务",
      "公司简介", "全国性股份制商业银行", "巨潮资讯、同花顺", "2026-11-22T08:00:00+08:00",
    ]) expect(html).toContain(text);
    expect(html).toContain(">-<");
  });

  it("shows explicit empty states and partial-data warnings", () => {
    const html = renderToString(createElement(FinancialPanel, {
      payload: {
        sectors: { concepts: [] },
        company: null,
        warnings: ["巨潮资讯获取失败", "同花顺主营业务获取失败"],
        reports: [],
      },
    }));

    expect(html).toContain("暂无概念板块数据");
    expect(html).toContain("暂无公司资料");
    expect(html).toContain("部分资料加载失败");
    expect(html).toContain("巨潮资讯获取失败；同花顺主营业务获取失败");
    expect(html).toContain("暂无财报数据");
  });
});

describe("筹码十字光标日期", () => {
  it("日周月 K 使用交易日，分钟 K 使用分钟时间所属日期", () => {
    expect(crosshairTradeDate({ kLineData: { date: "2026-11-20" } })).toBe("2026-11-20");
    expect(crosshairTradeDate({ kLineData: { datetime: "2026-11-19T09:31:00+08:00" } })).toBe("2026-11-19");
    expect(crosshairTradeDate({ kLineData: null })).toBeNull();
  });
});

describe("行情图表周期", () => {
  it("在同一区域展示分时、日周月和分钟入口，不再使用独立 Tab", () => {
    const html = renderToString(createElement(
      MemoryRouter,
      { initialEntries: ["/stocks/600000.SH"] },
      createElement(Routes, null, createElement(Route, {
        path: "/stocks/:symbol", element: createElement(StockDetailPage),
      })),
    ));

    expect(html).toContain("行情图表");
    expect(html).toContain("分时");
    expect(html).toContain("日 K");
    expect(html).toContain("周 K");
    expect(html).toContain("月 K");
    expect(html).toContain("分钟 K");
    expect(html).toContain("公司资料、板块归属与财报");
    expect(html).not.toContain("ant-tabs");
  });
});
