import { describe, expect, it } from "vitest";
import {
  budgetItems,
  budgetLevel,
  candidateByTrial,
  campaignStatus,
  configDiff,
  formatDiffValue,
  isDataUnavailable,
  latestPublishByCampaign,
  metricSummary,
  pct,
  trialStatus,
  verdictInfo,
} from "./labShared.js";

describe("研究项目状态", () => {
  it("映射项目与候选状态", () => {
    expect(campaignStatus("running").text).toBe("运行中");
    expect(campaignStatus("budget_exceeded").color).toBe("error");
    expect(campaignStatus("unknown")).toEqual({ text: "unknown", color: "default" });
    expect(trialStatus("scored").text).toBe("已评分");
    expect(trialStatus("failed").color).toBe("error");
  });

  it("门禁与数据不可用判断", () => {
    expect(verdictInfo("ok").text).toBe("通过");
    expect(verdictInfo("insufficient").text).toBe("样本不足");
    expect(verdictInfo(null).text).toBe("-");
    expect(isDataUnavailable("DATA_INSUFFICIENT")).toBe(true);
    expect(isDataUnavailable("DATA_UNAVAILABLE")).toBe(true);
    expect(isDataUnavailable("TIMEOUT")).toBe(false);
  });
});

describe("预算用量", () => {
  it("只为登记了预算的维度计算比例，不把缺失当 0", () => {
    const items = budgetItems({ trials: 20, tokens: 0 }, { trials: 5, tokens: 100 });
    expect(items).toHaveLength(1);
    expect(items[0]).toMatchObject({ key: "trials", limit: 20, used: 5 });
    expect(items[0].ratio).toBeCloseTo(0.25);
    expect(budgetItems(undefined, undefined)).toEqual([]);
  });

  it("按最大占用比例分级", () => {
    expect(budgetLevel([])).toBe("ok");
    expect(budgetLevel([{ ratio: 0.7 }])).toBe("warn");
    expect(budgetLevel([{ ratio: 0.86 }])).toBe("branch_paused");
    expect(budgetLevel([{ ratio: 0.96 }])).toBe("experiments_stopped");
    expect(budgetLevel([{ ratio: 1.2 }])).toBe("exhausted");
  });
});

describe("配置 diff", () => {
  it("逐层下钻对象、数组按叶子比较", () => {
    const base = { selection: { top_n: 20 }, factors: [{ name: "a", weight: 1 }] };
    const next = { selection: { top_n: 30 }, factors: [{ name: "a", weight: 2 }] };
    const changes = configDiff(base, next);
    expect(changes).toEqual([
      { path: "factors", before: [{ name: "a", weight: 1 }], after: [{ name: "a", weight: 2 }] },
      { path: "selection.top_n", before: 20, after: 30 },
    ]);
    expect(configDiff(base, base)).toEqual([]);
  });

  it("区分新增/移除字段并格式化取值", () => {
    const changes = configDiff({ a: 1 }, { b: 2 });
    expect(changes.map((item) => item.path)).toEqual(["a", "b"]);
    expect(formatDiffValue(undefined)).toBe("（移除）");
    expect(formatDiffValue(null)).toBe("null");
    expect(formatDiffValue({ x: 1 })).toBe('{"x":1}');
  });
});

describe("展示辅助", () => {
  it("格式化百分比与指标摘要", () => {
    expect(pct(0.1234)).toBe("12.34%");
    expect(pct(null)).toBe("-");
    expect(metricSummary({ sharpe_ratio: 1.234, annualized_return: 0.15, max_drawdown: -0.08 }))
      .toBe("夏普 1.23 · 年化 15.00% · 回撤 -8.00%");
    expect(metricSummary({ sharpe: 0.8 })).toBe("夏普 0.80");
    expect(metricSummary(null)).toBe("-");
  });

  it("按项目取最近一次发布", () => {
    const latest = latestPublishByCampaign([
      { publish_id: 1, campaign_id: 7, to_version: 1 },
      { publish_id: 3, campaign_id: 7, to_version: 2 },
      { publish_id: 2, campaign_id: null, to_version: 1 },
      { publish_id: 2, campaign_id: 8, to_version: 4 },
    ]);
    expect(latest.get(7).publish_id).toBe(3);
    expect(latest.get(8).publish_id).toBe(2);
    expect(latest.has(null)).toBe(false);
  });

  it("按 trial_id 查找报告候选", () => {
    const candidates = [{ trial_id: 5, rank: 1 }];
    expect(candidateByTrial(candidates, "5").rank).toBe(1);
    expect(candidateByTrial(candidates, 6)).toBeNull();
  });
});
