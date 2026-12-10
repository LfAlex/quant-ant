import { describe, expect, it, vi } from "vitest";
import {
  buildEquityOption, buildPositionItems, buildTrainingTooltip, careerResetText, estimateBuyCost,
  fetchTrainingChips, formatTrainingChartTime, insufficientFundsText, maxAffordableBuyQuantity,
  mergeTrainingBars, shouldRefreshCareer, submitTrainingAction, toTrainingChartData,
  shouldAppendIncrement, trainingActionDisabled, trainingActionTime, trainingChipCacheKey,
  trainingChipCursor, trainingDataVersion, trainingDateRange, trainingReturnText,
  trainingShortcutAction,
} from "./KlineTrainingPage.jsx";

const bar = {
  seq: 61, open: 10, high: 12, low: 9, close: 11, volume: 1000,
  ma: { 5: 10.5, 10: 10.2, 20: 10.1, 60: 9.8 },
};

describe("训练周期切换的图表数据批次", () => {
  it("操作推进 revision 不改变 dataVersion，周期 / 加载批次变化才改变", () => {
    const base = { session_id: "s1", period: "day", revision: 0 };
    expect(trainingDataVersion(base, 1)).toBe(trainingDataVersion({ ...base, revision: 7 }, 1));
    expect(trainingDataVersion({ ...base, period: "week" }, 1))
      .not.toBe(trainingDataVersion(base, 1));
    expect(trainingDataVersion(base, 2)).not.toBe(trainingDataVersion(base, 1));
    expect(trainingDataVersion(null, 0)).toBe("none-none-0");
  });

  it("跨周期 / 跨会话返回不走增量，避免 markers 与 bars 坐标系错配", () => {
    const current = { session_id: "s1", period: "day", bars: [{}, {}] };
    const fresh = { session_id: "s1", period: "day", bars: [{}, {}, {}] };
    expect(shouldAppendIncrement(current, fresh)).toBe(true);
    expect(shouldAppendIncrement(current, { ...fresh, period: "week" })).toBe(false);
    expect(shouldAppendIncrement(current, { ...fresh, session_id: "s2" })).toBe(false);
    expect(shouldAppendIncrement(current, { ...fresh, bars: [{}] })).toBe(false);
  });
});

describe("训练图表适配", () => {
  it("使用序号 timestamp 并展开后端 MA，不伪造真实时间", () => {
    const data = toTrainingChartData(bar);
    expect(data.timestamp).toBe(61);
    expect(data.ma5).toBe(10.5);
    expect(data.ma60).toBe(9.8);
  });

  it("活跃训练 tooltip 不含真实日期，结束后才插入已揭示日期", () => {
    expect(buildTrainingTooltip({ current: bar }).some((row) => row.title === "真实日期")).toBe(false);
    const finished = buildTrainingTooltip({ current: { ...bar, date: "2024-03-08" } });
    expect(finished[1]).toEqual({ title: "真实日期", value: "2024-03-08" });
  });

  it("历史K线显示到当前最新已揭示K线的涨跌幅", () => {
    const tooltip = buildTrainingTooltip({ current: bar, latestClose: 12.1 });
    expect(tooltip.at(-1)).toEqual({ title: "至今涨跌幅", value: { text: "+10.00%", color: "#d9363e" } });
    const loss = buildTrainingTooltip({ current: bar, latestClose: 9.9 });
    expect(loss.at(-1)).toEqual({ title: "至今涨跌幅", value: { text: "-10.00%", color: "#159a75" } });
    const current = buildTrainingTooltip({ current: bar, latestClose: bar.close });
    expect(current.at(-1).value.text).toBe("0.00%");
  });

  it("活跃分钟图使用序号和时间，结束后才显示真实时间", () => {
    const active = toTrainingChartData({ ...bar, cursor: 47, time: "14:55" });
    expect(formatTrainingChartTime(48, [active], true)).toBe("第 48 根 14:55");
    const finished = { ...active, datetime: "2024-03-08T14:55:00+08:00" };
    expect(formatTrainingChartTime(48, [finished], true)).toBe("2024-03-08 14:55");
    expect(formatTrainingChartTime(48, [active], false)).toBe("第 48 根");
  });

  it("分钟操作明细按成交和揭示分钟游标显示", () => {
    const action = {
      seq: 2, execution_index: 1, revealed_index: 1,
      execution_minute_cursor: 48, revealed_minute_cursor: 49,
    };
    expect(trainingActionTime(action, true)).toBe("第 49 根 / 第 50 根");
    expect(trainingActionTime({ ...action, revealed_minute_cursor: 48 }, true)).toBe("第 49 根");
    expect(trainingActionTime(action, false)).toBe("第 2 日");
    const current = { ...action, execution_index: 0, revealed_index: 1, price_source: "close" };
    expect(trainingActionTime(current, true)).toBe("第 49 根");
    expect(trainingActionTime(current, false)).toBe("第 1 日");
    expect(trainingActionTime({ ...current, price_source: "open" }, false)).toBe("第 1 / 2 日");
  });

  it("权益曲线按第 N 根对齐服务端权益", () => {
    const option = buildEquityOption([{ seq: 60, equity: 1000000 }, { seq: 61, equity: 1000100 }]);
    expect(option.xAxis.data).toEqual(["第 60 根", "第 61 根"]);
    expect(option.series[0].data).toEqual([1000000, 1000100]);
  });

  it("分页按全局 cursor 去重排序，前置历史不改变训练坐标", () => {
    const merged = mergeTrainingBars(
      [{ cursor: 100, training_index: 0, close: 10 }, { cursor: 101, training_index: 1, close: 11 }],
      [{ cursor: 99, training_index: null, close: 9 }, { cursor: 100, training_index: 0, close: 10.5 }],
    );
    expect(merged.map((item) => item.cursor)).toEqual([99, 100, 101]);
    expect(merged[1].close).toBe(10.5);
    expect(toTrainingChartData(merged[0]).timestamp).toBe(100);
    expect(toTrainingChartData(merged[1]).timestamp).toBe(101);
  });
});

describe("训练筹码请求", () => {
  it("只使用脱敏 cursor，并区分周期和 revision 缓存", () => {
    expect(trainingChipCursor({ kLineData: { cursor: 0, date: "2024-01-01" } })).toBe(0);
    expect(trainingChipCursor({ kLineData: { cursor: 47 } })).toBe(47);
    expect(trainingChipCursor({ kLineData: { seq: 48 } })).toBeNull();
    expect(trainingChipCursor(null)).toBeNull();
    expect(trainingChipCacheKey("s1", "day", 3, 47)).toBe("s1:day:3:47");
    expect(trainingChipCacheKey("s1", "day", 4, 47)).not.toBe("s1:day:3:47");
  });

  it("请求不携带股票身份或真实日期", async () => {
    const client = { get: vi.fn(async () => ({ points: [] })) };
    await fetchTrainingChips(client, "session-1", "15", 47);
    expect(client.get).toHaveBeenCalledWith(
      "/api/kline-training/sessions/session-1/chip-distribution",
      { period: "15", cursor: 47 },
    );
  });
});

describe("训练操作请求", () => {
  it("始终携带当前 revision，成功响应由调用方整体替换会话", async () => {
    const payload = { visible_count: 61, revision: 1 };
    const client = { post: vi.fn(async () => payload) };
    await expect(submitTrainingAction(client, "abc", "buy", 0, "week")).resolves.toBe(payload);
    expect(client.post).toHaveBeenCalledWith("/api/kline-training/sessions/abc/actions", {
      action: "buy", expected_revision: 0, period: "week",
    });
  });

  it("悬浮菜单提供四种仓位，部分卖出数量不足一手时禁用", () => {
    expect(buildPositionItems("buy").map((item) => item.label)).toEqual([
      "全仓买入", "半仓买入", "三分之一仓买入", "四分之一仓买入",
    ]);
    const sells = buildPositionItems("sell", 300);
    expect(sells.map((item) => item.label)).toEqual([
      "全部卖出", "半仓卖出", "三分之一仓卖出", "四分之一仓卖出",
    ]);
    expect(sells.map((item) => item.disabled)).toEqual([false, false, false, true]);
  });

  it("非全仓操作提交 position，全仓保持原请求格式", async () => {
    const client = { post: vi.fn(async () => ({})) };
    await submitTrainingAction(client, "abc", "buy", 3, "day", "third");
    expect(client.post).toHaveBeenLastCalledWith("/api/kline-training/sessions/abc/actions", {
      action: "buy", expected_revision: 3, period: "day", position: "third",
    });
    await submitTrainingAction(client, "abc", "sell", 4, "week", "full");
    expect(client.post).toHaveBeenLastCalledWith("/api/kline-training/sessions/abc/actions", {
      action: "sell", expected_revision: 4, period: "week",
    });
  });

  it("409 原样抛出，不合成新 K 线或成功状态", async () => {
    const conflict = Object.assign(new Error("进度已变化"), { status: 409 });
    const client = { post: vi.fn(async () => { throw conflict; }) };
    await expect(submitTrainingAction(client, "abc", "hold", 0)).rejects.toBe(conflict);
  });

  it("请求中、已结束和非法持仓状态禁用操作", () => {
    const active = { status: "active", account: { quantity: 0, cash: 10000 } };
    expect(trainingActionDisabled(active, "buy", false)).toBe(false);
    expect(trainingActionDisabled(active, "sell", false)).toBe(true);
    expect(trainingActionDisabled(active, "hold", true)).toBe(true);
    expect(trainingActionDisabled({ ...active, status: "finished" }, "hold", false)).toBe(true);
    expect(trainingActionDisabled({ ...active, account: { quantity: 100, cash: 5000 } }, "buy", false)).toBe(false);
    expect(trainingActionDisabled({ ...active, account: { quantity: 100, cash: 0 } }, "buy", false)).toBe(true);
    expect(trainingActionDisabled({ ...active, account: { quantity: 100 } }, "sell", false)).toBe(false);
    expect(trainingActionDisabled({
      ...active, period: "month", next_available: { day: true, week: true, month: false },
    }, "hold", false)).toBe(true);
  });
});

describe("训练快捷键", () => {
  const keyboardEvent = (key, overrides = {}) => ({
    key,
    target: { closest: () => null },
    ...overrides,
  });

  it("B/S 全仓、Shift+B/S 半仓，Enter 观望，其他键不映射", () => {
    expect(trainingShortcutAction(keyboardEvent("b"))).toEqual({ action: "buy", position: "full" });
    expect(trainingShortcutAction(keyboardEvent("B"))).toEqual({ action: "buy", position: "full" });
    expect(trainingShortcutAction(keyboardEvent("s"))).toEqual({ action: "sell", position: "full" });
    expect(trainingShortcutAction(keyboardEvent("S"))).toEqual({ action: "sell", position: "full" });
    expect(trainingShortcutAction(keyboardEvent("B", { shiftKey: true }))).toEqual({ action: "buy", position: "half" });
    expect(trainingShortcutAction(keyboardEvent("S", { shiftKey: true }))).toEqual({ action: "sell", position: "half" });
    expect(trainingShortcutAction(keyboardEvent("Enter"))).toEqual({ action: "hold", position: "full" });
    expect(trainingShortcutAction(keyboardEvent("a"))).toBeNull();
  });

  it("编辑控件、组合键和长按重复事件不触发交易", () => {
    expect(trainingShortcutAction(keyboardEvent("b", {
      target: { closest: () => ({ tagName: "INPUT" }) },
    }))).toBeNull();
    expect(trainingShortcutAction(keyboardEvent("s", {
      target: { isContentEditable: true, closest: () => null },
    }))).toBeNull();
    for (const modifier of ["ctrlKey", "metaKey", "altKey"]) {
      expect(trainingShortcutAction(keyboardEvent("b", { [modifier]: true }))).toBeNull();
    }
    expect(trainingShortcutAction(keyboardEvent("Enter", { repeat: true }))).toBeNull();
  });
});

describe("模拟生涯账户", () => {
  it("仅在训练从活跃变为结束时刷新生涯，普通操作和重复复盘不刷新", () => {
    const active = { status: "active" };
    const finished = { status: "finished" };
    expect(shouldRefreshCareer(active, { ...active, visible_count: 61 })).toBe(false);
    expect(shouldRefreshCareer(active, finished)).toBe(true);
    expect(shouldRefreshCareer(finished, finished)).toBe(false);
    expect(shouldRefreshCareer(null, active)).toBe(false);
  });

  it("生成爆仓、暴富提示，普通结算不显示重置事件", () => {
    expect(careerResetText("bankruptcy")).toBe("爆仓，已重置为 1 万元");
    expect(careerResetText("windfall")).toBe("暴富，已重置为 1 万元");
    expect(careerResetText(null)).toBe("");
  });

  it("当局收益率明确显示盈利、亏损或持平", () => {
    expect(trainingReturnText(1.234)).toBe("+1.23% · 盈利");
    expect(trainingReturnText(-2)).toBe("-2.00% · 亏损");
    expect(trainingReturnText(0)).toBe("0.00% · 持平");
    expect(trainingReturnText(null)).toBe("--");
  });

  it("历史记录只在后端揭示真实区间后展示起止日期", () => {
    expect(trainingDateRange("2024-01-02", "2024-07-30")).toBe("2024-01-02 至 2024-07-30");
    expect(trainingDateRange(null, null)).toBe("--");
    expect(trainingDateRange("2024-01-02", null)).toBe("--");
  });
});

describe("买入资金预估与不足提示", () => {
  it("按佣金与过户费口径计算一手成本与可买股数", () => {
    expect(estimateBuyCost("600000.SH", 10, 100)).toBeCloseTo(1005.02, 2);
    expect(estimateBuyCost("000001.SZ", 10, 100)).toBeCloseTo(1005, 2);
    expect(maxAffordableBuyQuantity("600000.SH", 10000, 10)).toBe(900);
    expect(maxAffordableBuyQuantity("000001.SZ", 1005, 10)).toBe(100);
    expect(maxAffordableBuyQuantity("600000.SH", 1000, 10)).toBe(0);
    expect(maxAffordableBuyQuantity("600000.SH", 10000, 0)).toBe(0);
  });

  it("资金不足提示带出现金、收盘价与一手成本", () => {
    const text = insufficientFundsText({ account: { cash: 900, last_price: 10 } });
    expect(text).toContain("资金不足");
    expect(text).toContain("900.00");
    expect(text).toContain("1,005.02");
    expect(insufficientFundsText(null)).toBe("");
  });
});
