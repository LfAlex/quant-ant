import { describe, expect, it } from "vitest";
import {
  buildMergedLadder,
  buildTraderSeatBoards,
  buildSeatTagOptions,
  filterSeatsByTag,
  filterTraderSymbols,
  SEAT_TAG_COLUMN,
  TRADER_SEAT_COLUMNS,
  REASON_SCOPE_COLUMN,
  reasonScope,
  mergeScopes,
  seatScale,
  splitLadderTags,
  numSorter,
  volumeRankColumn,
  volumePriorityColumn,
  VOLUME_BURST_COLUMNS,
  VOLUME_TURNOVER_COLUMNS,
  BUY_AMOUNT_COLOR,
  SELL_AMOUNT_COLOR,
} from "./ReplayPage.jsx";

describe("龙虎榜席位标签", () => {
  it("席位重建时保留标签字段，标签列按类型渲染", () => {
    const { buyRows } = buildTraderSeatBoards([
      {
        seat_name: "国泰海通南京太平南路", category: "游资",
        seat_tag: "作手新一", seat_tag_type: "hot_money", buy_amount: 100,
      },
    ]);
    expect(buyRows[0].seat_tag).toBe("作手新一");
    expect(buyRows[0].seat_tag_type).toBe("hot_money");
    expect(SEAT_TAG_COLUMN.dataIndex).toBe("seat_tag");
    expect(SEAT_TAG_COLUMN.render("作手新一", { seat_tag_type: "hot_money" })).toBeTruthy();
    expect(SEAT_TAG_COLUMN.render("", {})).toBe("-");
  });
});

describe("龙虎榜单日 / 多日累计口径与席位量级联动", () => {
  it("reasonScope 识别单日榜与多日累计榜（与后端同关键词）", () => {
    expect(reasonScope("日换手率达到20%的前5只证券")).toBe("单日");
    expect(reasonScope("有价格涨跌幅限制的日收盘价格涨幅达到15%的前五只证券")).toBe("单日");
    expect(reasonScope("连续三个交易日内，涨幅偏离值累计达到20%的证券")).toBe("多日累计");
    expect(reasonScope("严重异常期间日收盘价格涨幅偏离值累计达到100%的证券")).toBe("多日累计");
    expect(reasonScope(null)).toBe("单日");
  });

  it("mergeScopes 聚合为单日 / 多日累计 / 混合", () => {
    expect(mergeScopes([])).toBe("单日");
    expect(mergeScopes(["单日", "单日"])).toBe("单日");
    expect(mergeScopes(["多日累计"])).toBe("多日累计");
    expect(mergeScopes(["单日", "多日累计"])).toBe("混合");
  });

  it("buildTraderSeatBoards 优先用后端口径，缺失时按 reason 兜底", () => {
    const { buyRows } = buildTraderSeatBoards([
      { seat_name: "机构专用", reason: "日涨幅达到15%的前5只证券", reason_scope: "单日", buy_amount: 1e8 },
      { seat_name: "机构专用", reason: "连续三个交易日内，涨幅偏离值累计达到20%的证券", buy_amount: 2e8 },
      { seat_name: "沪股通专用", reason: "严重异常期间日收盘价格涨幅偏离值累计达到100%的证券", buy_amount: 5e7 },
    ]);
    expect(buyRows.find((item) => item.seat_name === "机构专用").reason_scope).toBe("混合");
    expect(buyRows.find((item) => item.seat_name === "沪股通专用").reason_scope).toBe("多日累计");
  });

  it("seatScale 只对单日榜给出占比，累计榜与无成交额时占比不适用", () => {
    const single = seatScale(
      { buy_amount: 1e8, sell_amount: 5e7, net_amount: 5e7, reason_scope: "单日" }, 1e9,
    );
    expect(single.turnover).toBe(1.5e8);
    expect(single.share).toBe(15);
    expect(single.cumulative).toBe(false);
    const cumulative = seatScale({ buy_amount: 1e8, reason_scope: "多日累计" }, 1e9);
    expect(cumulative.share).toBeNull();
    expect(cumulative.cumulative).toBe(true);
    expect(seatScale({ buy_amount: 1e8, reason_scope: "单日" }, 0).share).toBeNull();
  });

  it("席位净买榜列定义包含口径列", () => {
    expect(TRADER_SEAT_COLUMNS).toContain(REASON_SCOPE_COLUMN);
    expect(REASON_SCOPE_COLUMN.dataIndex).toBe("reason_scope");
    expect(REASON_SCOPE_COLUMN.render("多日累计")).toBeTruthy();
  });
});

describe("席位净买榜按买入 / 卖出 / 净买额 / 涉及个股页面排序", () => {
  const byField = (field) => TRADER_SEAT_COLUMNS.find((col) => col.dataIndex === field);
  const sortableFields = ["buy_amount", "sell_amount", "net_amount", "symbols"];

  it("四个数值列均可点击排序，且首次点击为降序（大额 / 多股在前）", () => {
    for (const field of sortableFields) {
      const col = byField(field);
      expect(col, `${field} 列存在`).toBeTruthy();
      expect(typeof col.sorter).toBe("function");
      expect(col.sortDirections?.[0]).toBe("descend");
    }
  });

  it("各列 sorter 按自身字段比较，金额与个股数互不影响", () => {
    const rows = [
      { buy_amount: 1e8, sell_amount: 9e8, net_amount: -8e8, symbols: 2 },
      { buy_amount: 5e8, sell_amount: 1e8, net_amount: 4e8, symbols: 7 },
    ];
    expect(byField("buy_amount").sorter(rows[1], rows[0])).toBeGreaterThan(0);
    expect(byField("sell_amount").sorter(rows[1], rows[0])).toBeLessThan(0);
    expect(byField("net_amount").sorter(rows[1], rows[0])).toBeGreaterThan(0);
    expect(byField("symbols").sorter(rows[1], rows[0])).toBeGreaterThan(0);
  });

  it("默认按净买额降序，与后端返回口径一致；席位 / 类型 / 标签不做排序", () => {
    expect(byField("net_amount").defaultSortOrder).toBe("descend");
    for (const field of ["seat_name", "category", "seat_tag"]) {
      expect(byField(field).sorter).toBeUndefined();
    }
    expect(TRADER_SEAT_COLUMNS).toContain(SEAT_TAG_COLUMN);
  });

  it("买入金额显示红色、卖出金额显示绿色，不随正负变化", () => {
    expect(byField("buy_amount").render(1e8).props.style.color).toBe(BUY_AMOUNT_COLOR);
    expect(byField("sell_amount").render(1e8).props.style.color).toBe(SELL_AMOUNT_COLOR);
    expect(BUY_AMOUNT_COLOR).toBe("#d9363e");
    expect(SELL_AMOUNT_COLOR).toBe("#159a75");
  });
});

describe("龙虎榜复盘查询条件", () => {
  const symbols = [
    { symbol: "000678.SZ", name: "襄阳轴承" },
    { symbol: "600000.SH", name: "浦发银行" },
  ];

  it("个股搜索按代码或名称模糊匹配，空关键字返回全部", () => {
    expect(filterTraderSymbols(symbols, "")).toBe(symbols);
    expect(filterTraderSymbols(symbols, "  ")).toBe(symbols);
    expect(filterTraderSymbols(symbols, "0006")).toEqual([symbols[0]]);
    expect(filterTraderSymbols(symbols, "浦发")).toEqual([symbols[1]]);
    expect(filterTraderSymbols(symbols, "不存在")).toEqual([]);
  });

  it("标签下拉从当日席位去重生成，按出现次数降序", () => {
    const seats = [
      { seat_name: "A", seat_tag: "章盟主" },
      { seat_name: "B", seat_tag: "拉萨天团" },
      { seat_name: "C", seat_tag: "章盟主" },
      { seat_name: "D", seat_tag: "" },
      { seat_name: "E", seat_tag: null },
    ];
    expect(buildSeatTagOptions(seats)).toEqual([
      { value: "章盟主", label: "章盟主" },
      { value: "拉萨天团", label: "拉萨天团" },
    ]);
  });

  it("席位标签筛选精确匹配所选标签，未选时返回全部", () => {
    const seats = [
      { seat_name: "A", seat_tag: "章盟主" },
      { seat_name: "B", seat_tag: "拉萨天团" },
      { seat_name: "C", seat_tag: "章盟主" },
    ];
    expect(filterSeatsByTag(seats, "章盟主").map((row) => row.seat_name)).toEqual(["A", "C"]);
    expect(filterSeatsByTag(seats, null)).toBe(seats);
    expect(filterSeatsByTag(seats, "不存在")).toEqual([]);
  });
});

describe("爆量复盘榜列按入榜规则优先级展示", () => {
  it("两榜首列均为名次且默认升序，含入榜优先级列", () => {
    for (const columns of [VOLUME_BURST_COLUMNS, VOLUME_TURNOVER_COLUMNS]) {
      expect(columns[0]).toBe(volumeRankColumn);
      expect(columns[0].dataIndex).toBe("rank");
      expect(columns[0].defaultSortOrder).toBe("ascend");
      expect(columns).toContain(volumePriorityColumn);
      expect(volumePriorityColumn.dataIndex).toBe("priority_label");
    }
  });

  it("指标列均可点击排序，优先级按 priority 数值升序", () => {
    const numericColumns = VOLUME_BURST_COLUMNS.filter((col) => col.sorter);
    // 名次 + 优先级 + 7 个数值指标
    expect(numericColumns).toHaveLength(9);
    // 名次 + 优先级 + 4 个数值指标
    expect(VOLUME_TURNOVER_COLUMNS.filter((col) => col.sorter)).toHaveLength(6);
    expect(volumePriorityColumn.sorter({ priority: 0 }, { priority: 3 })).toBeLessThan(0);
    expect(volumePriorityColumn.sorter({ priority: 2 }, { priority: 1 })).toBeGreaterThan(0);
  });

  it("数值排序器按字段比较，空值视为 0", () => {
    const sorter = numSorter("score");
    expect(sorter({ score: 15 }, { score: 5 })).toBeGreaterThan(0);
    expect(sorter({ score: -6 }, { score: 5 })).toBeLessThan(0);
    expect(sorter({ score: null }, { score: 0 })).toBe(0);
  });
});

describe("buildTraderSeatBoards", () => {
  it("按席位合并流水，买卖各自成榜并按金额降序，同席位双边展示", () => {
    const { buyRows, sellRows } = buildTraderSeatBoards([
      { seat_name: "机构专用", category: "机构", buy_amount: 1e8, sell_amount: 2e7, net_amount: 8e7 },
      { seat_name: "机构专用", category: "机构", buy_amount: 3e8, sell_amount: 1e7, net_amount: 2.9e8 },
      { seat_name: "华鑫证券上海分公司", category: "游资", buy_amount: 0, sell_amount: 4e8, net_amount: -4e8 },
      { seat_name: "中信证券北京", category: "游资", buy_amount: 2e8, sell_amount: 1e8, net_amount: 1e8 },
    ]);

    expect(buyRows.map((item) => item.seat_name)).toEqual(["机构专用", "中信证券北京"]);
    expect(buyRows[0].buy_amount).toBe(4e8);
    expect(buyRows[0].sell_amount).toBe(3e7);
    expect(buyRows[0].net_amount).toBe(3.7e8);

    expect(sellRows.map((item) => item.seat_name)).toEqual([
      "华鑫证券上海分公司",
      "中信证券北京",
      "机构专用",
    ]);
    expect(sellRows[2].buy_amount).toBe(4e8);
    expect(sellRows[2].sell_amount).toBe(3e7);
  });

  it("净额缺失时按买卖差额计算，空数据返回空榜", () => {
    const { buyRows, sellRows } = buildTraderSeatBoards([
      { seat_name: "A", buy_amount: 5, sell_amount: 2 },
    ]);
    expect(buyRows[0].net_amount).toBe(3);
    expect(sellRows[0].net_amount).toBe(3);
    expect(buildTraderSeatBoards()).toEqual({ buyRows: [], sellRows: [] });
  });
});

describe("buildMergedLadder", () => {
  const kelai = { symbol: "603960.SH", name: "克来机电", first_time: "09:30:00" };
  const other = { symbol: "000001.SZ", name: "平安银行", first_time: "09:31:00" };

  it("同一只股票在多个题材下只展示一次，并合并全部标签", () => {
    const [level] = buildMergedLadder([
      {
        boards: 6,
        count: 2,
        themes: [
          { name: "机器人", symbols: [kelai] },
          { name: "新型工业化", symbols: [kelai, other] },
        ],
      },
    ]);

    expect(level.symbols).toHaveLength(2);
    expect(level.symbols[0]).toMatchObject({ symbol: "603960.SH", tags: ["机器人", "新型工业化"] });
    expect(level.symbols[1]).toMatchObject({ symbol: "000001.SZ", tags: ["新型工业化"] });
  });

  it("跨板层重复个股只保留一次，无题材时按 symbols 兜底", () => {
    const ladder = buildMergedLadder([
      { boards: 6, count: 1, symbols: [kelai] },
      { boards: 5, count: 2, themes: [{ name: "机器人", symbols: [kelai, other] }] },
    ]);
    expect(ladder[0].symbols[0].tags).toEqual(["全部"]);
    expect(ladder[1].symbols.map((item) => item.symbol)).toEqual(["000001.SZ"]);
  });
});

describe("splitLadderTags", () => {
  it("最多展示三个重要标签，其余进入悬浮弹窗", () => {
    const tags = ["机器人", "新型工业化", "智能制造", "汽车零部件", "国企改革"];
    expect(splitLadderTags(tags)).toEqual({
      visible: ["机器人", "新型工业化", "智能制造"],
      hidden: ["汽车零部件", "国企改革"],
    });
    expect(splitLadderTags(["A", "B"]).hidden).toEqual([]);
    expect(splitLadderTags(null)).toEqual({ visible: [], hidden: [] });
  });
});
