import { describe, expect, it } from "vitest";
import {
  buildEtfColumns,
  buildEtfProxyOption,
  buildIndustryDailyFlowOption,
  buildIndustryFlowOption,
  compareNullableNumbers,
  flowStatusText,
} from "./MarketPage.jsx";

const flow = {
  trade_dates: ["2026-11-18", "2026-11-19", "2026-11-20"],
  items: [
    {
      industry: "电力",
      cumulative_amount: 600000000,
      streak_direction: "inflow",
      daily: [
        { trade_date: "2026-11-18", amount: 100000000, coverage_ratio: 1 },
        { trade_date: "2026-11-19", amount: 200000000, coverage_ratio: 1 },
        { trade_date: "2026-11-20", amount: 300000000, coverage_ratio: 1 },
      ],
    },
    {
      industry: "银行",
      cumulative_amount: null,
      streak_direction: null,
      daily: [
        { trade_date: "2026-11-18", amount: -100000000, coverage_ratio: 1 },
        { trade_date: "2026-11-19", amount: null, coverage_ratio: 0 },
        { trade_date: "2026-11-20", amount: -300000000, coverage_ratio: 1 },
      ],
    },
  ],
};

describe("行业资金流热力图", () => {
  it("按行业与交易日生成矩阵并使用对称红绿色阶", () => {
    const option = buildIndustryFlowOption(flow);

    expect(option.series[0].type).toBe("heatmap");
    expect(option.series[0].data).toHaveLength(6);
    expect(option.series[0].data[0].value).toEqual([0, 0, 100000000]);
    expect(option.visualMap.min).toBe(-300000000);
    expect(option.visualMap.max).toBe(300000000);
    expect(option.visualMap.inRange.color).toEqual(["#2f9e44", "#f5f5f5", "#d9363e"]);
  });

  it("缺失金额保留为空并显示灰色，不转成 0", () => {
    const option = buildIndustryFlowOption(flow);
    const missing = option.series[0].data[4];

    expect(missing.value[2]).toBeNull();
    expect(missing.itemStyle.color).toBe("#d9d9d9");
    expect(option.series[0].label.formatter(missing)).toBe("-");
  });

  it("展示连续流入、流出、方向不一致和数据不足", () => {
    expect(flowStatusText(flow.items[0])).toBe("连续3日流入");
    expect(flowStatusText({ streak_direction: "outflow" })).toBe("连续3日流出");
    expect(flowStatusText({ streak_direction: "mixed" })).toBe("方向不一致");
    expect(flowStatusText({ streak_direction: null })).toBe("数据不足");
  });
});

describe("行业单日资金流图", () => {
  it("按所选交易日取数并按净流入降序展示", () => {
    const option = buildIndustryDailyFlowOption(flow, "2026-11-20");

    expect(option.series[0].type).toBe("bar");
    expect(option.yAxis.data).toEqual(["电力", "银行"]);
    expect(option.series[0].data.map((item) => item.value)).toEqual([300000000, -300000000]);
    expect(option.series[0].data[0].itemStyle.color).toBe("#d9363e");
    expect(option.series[0].data[1].itemStyle.color).toBe("#2f9e44");
    const tooltip = option.tooltip.formatter([{ dataIndex: 0 }]);
    expect(tooltip).toContain("2026-11-20");
    expect(tooltip).toContain("3.00 亿");
    expect(tooltip).toContain("覆盖率 100.0%");
  });

  it("切换日期后保留缺失金额且不按 0 处理", () => {
    const option = buildIndustryDailyFlowOption(flow, "2026-11-19");

    expect(option.series[0].data[1].value).toBeNull();
    expect(option.series[0].data[1].itemStyle.color).toBe("#d9d9d9");
    expect(option.series[0].label.formatter({ value: null })).toBe("-");
  });
});

describe("ETF 净申购表格排序", () => {
  it("三个单日列和累计列均可双向排序，累计默认降序", () => {
    const columns = buildEtfColumns({ trade_dates: flow.trade_dates });
    const amountColumns = columns.slice(2);

    expect(amountColumns).toHaveLength(4);
    for (const column of amountColumns) {
      expect(column.sortDirections).toEqual(["descend", "ascend"]);
      expect(column.sorter).toBeTypeOf("function");
    }
    expect(columns.at(-1).defaultSortOrder).toBe("descend");
    expect(amountColumns.slice(0, 3).every((column) => column.defaultSortOrder === undefined)).toBe(true);

    const rows = [
      { cumulative_estimated_amount: 100000000 },
      { cumulative_estimated_amount: 300000000 },
      { cumulative_estimated_amount: 200000000 },
    ];
    rows.sort((left, right) => -columns.at(-1).sorter(left, right));
    expect(rows.map((row) => row.cumulative_estimated_amount)).toEqual([300000000, 200000000, 100000000]);
  });

  it("每日列比较对应日期金额，缺失值不转成 0", () => {
    const columns = buildEtfColumns({ trade_dates: flow.trade_dates });
    const left = { daily: [{ estimated_amount: 100000000 }] };
    const right = { daily: [{ estimated_amount: -100000000 }] };

    expect(columns[2].sorter(left, right)).toBeGreaterThan(0);
    expect(compareNullableNumbers(null, 0)).toBeGreaterThan(0);
    expect(compareNullableNumbers(0, undefined)).toBeLessThan(0);
    expect(compareNullableNumbers(null, undefined)).toBe(0);
  });
});

describe("ETF 净申购代理图", () => {
  it("展示逐日估算金额与覆盖数量", () => {
    const option = buildEtfProxyOption({
      days: [
        { trade_date: "2026-11-18", estimated_amount: 100000000, covered_etfs: 18, expected_etfs: 18 },
        { trade_date: "2026-11-19", estimated_amount: -50000000, covered_etfs: 17, expected_etfs: 18 },
      ],
    });

    expect(option.series[0].data[0].itemStyle.color).toBe("#d9363e");
    expect(option.series[0].data[1].itemStyle.color).toBe("#2f9e44");
    const tooltip = option.tooltip.formatter([{ dataIndex: 1 }]);
    expect(tooltip).toContain("17/18");
    expect(tooltip).toContain("-0.50 亿");
  });
});
