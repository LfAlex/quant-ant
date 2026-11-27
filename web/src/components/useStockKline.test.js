import { describe, expect, it } from "vitest";
import { MINUTE_PERIODS, reduceKlineMessage, upsertKlineBar } from "./useStockKline.js";
import { toChartData } from "./StockKLineChart.jsx";

const first = { date: "2026-11-13", open: 10, high: 11, low: 9, close: 10.5 };
const second = { date: "2026-11-14", open: 10.5, high: 11.5, low: 10, close: 11 };

describe("K 线单根增量", () => {
  it("追加新 bar、同时间修正 upsert，重复与旧数据不重绘", () => {
    const appended = upsertKlineBar([first], second);
    expect(appended.action).toBe("append");
    expect(appended.bars).toHaveLength(2);

    const corrected = upsertKlineBar(appended.bars, { ...second, close: 11.2 });
    expect(corrected.action).toBe("upsert");
    expect(corrected.bars).toHaveLength(2);
    expect(corrected.bars[1].close).toBe(11.2);
    expect(upsertKlineBar(corrected.bars, corrected.bars[1]).action).toBe("ignore");
    expect(upsertKlineBar(corrected.bars, { ...first, close: 9 }).action).toBe("upsert");
    expect(upsertKlineBar(corrected.bars, { ...first, date: "2026-11-12" }).action).toBe("ignore");
  });

  it("序列缺口触发 REST reset，正常序列保留增量", () => {
    const state = { bars: [first], lastSeq: 3 };
    expect(reduceKlineMessage(state, { type: "bar", seq: 5, bar: second }).action).toBe("reset");
    expect(reduceKlineMessage(state, { type: "reset", seq: 4 }).action).toBe("reset");
    expect(reduceKlineMessage(state, { type: "bar", seq: 3, bar: second }).action).toBe("ignore");
    const next = reduceKlineMessage(state, { type: "bar", seq: 4, bar: second });
    expect(next.action).toBe("append");
    expect(next.lastSeq).toBe(4);
  });

  it("分钟 bar 按 datetime 追加、修正并忽略旧数据", () => {
    const firstMinute = { datetime: "2026-11-13T09:30:00", close: 10 };
    const secondMinute = { datetime: "2026-11-13T09:31:00", close: 10.2 };
    const appended = upsertKlineBar([firstMinute], secondMinute);
    expect(appended.action).toBe("append");
    expect(upsertKlineBar(appended.bars, { ...secondMinute, close: 10.3 }).action).toBe("upsert");
    expect(upsertKlineBar(appended.bars, { ...firstMinute, datetime: "2026-11-13T09:29:00" }).action).toBe("ignore");
  });

  it("图表仅映射后端指标，不在前端计算公式", () => {
    const data = toChartData({ ...first, ma: { 5: 10.1 }, dif: 0.2, rsi: 66 });
    expect(data.ma5).toBe(10.1);
    expect(data.dif).toBe(0.2);
    expect(data.rsi).toBe(66);
    expect(data.timestamp).toBe(new Date("2026-11-13T00:00:00+08:00").getTime());
  });

  it("分钟 datetime 按上海时区映射，日 K 行为不变", () => {
    expect(MINUTE_PERIODS).toEqual(["1", "5", "10", "15", "30", "60"]);
    const data = toChartData({ ...first, datetime: "2026-11-13T09:30:00" });
    expect(data.timestamp).toBe(new Date("2026-11-13T09:30:00+08:00").getTime());
    expect(toChartData(first).timestamp).toBe(new Date("2026-11-13T00:00:00+08:00").getTime());
  });
});
