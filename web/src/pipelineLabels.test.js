import { describe, expect, it } from "vitest";
import {
  channelLabel,
  describeStep,
  formatDuration,
  stepDuration,
  stepLabel,
  unitLabel,
} from "./pipelineLabels.js";

describe("步骤中文名", () => {
  it("把后端英文步骤名映射成中文", () => {
    expect(stepLabel("ingest")).toBe("行情与另类数据入库");
    expect(stepLabel("hit_tracking")).toBe("命中跟踪写入");
    expect(stepLabel("llm_analysis")).toBe("AI 研报分析");
  });

  it("遇到未知步骤原样返回，不会变成空白", () => {
    expect(stepLabel("future_step")).toBe("future_step");
    expect(stepLabel(null)).toBe("-");
  });
});

describe("渠道中文名", () => {
  it("映射另类数据渠道", () => {
    expect(channelLabel("limit_pool")).toBe("涨停池");
    expect(channelLabel("top_traders")).toBe("龙虎榜");
    expect(channelLabel("daily")).toBe("日线行情");
  });

  it("复盘工作单元把渠道换成中文", () => {
    expect(unitLabel("2026-11-26:margin")).toBe("2026-11-26 · 两融明细");
    expect(unitLabel("symbol:600519.SH")).toBe("symbol:600519.SH");
  });
});

describe("步骤说明", () => {
  it("因子步骤展示行数与因子个数", () => {
    const text = describeStep({ name: "factors", detail: { rows: 2329616, dates: 21, factors: 30 } });
    expect(text).toContain("2,329,616");
    expect(text).toContain("21 个交易日");
    expect(text).toContain("30 个因子");
  });

  it("发布步骤区分涨停与炸板", () => {
    const text = describeStep({ name: "publish", detail: { market: { limit_up: 146, limit_break: 24 } } });
    expect(text).toBe("涨停 146 只，炸板 24 只");
  });

  it("跳过的步骤写清原因", () => {
    expect(describeStep({ name: "news", detail: { skipped: true } })).toBe("未配置新闻源，已跳过");
    expect(describeStep({ name: "llm_analysis", detail: { skipped: true } })).toBe("AI 分析未启用");
  });

  it("字段缺失时不会抛错", () => {
    expect(describeStep({ name: "factors" })).toContain("?");
    expect(describeStep({ name: "unknown", detail: {} })).toBe("");
  });
});

describe("耗时计算", () => {
  it("按起止时间算秒数并格式化", () => {
    const seconds = stepDuration({
      started_at: "2026-11-27T09:45:42",
      finished_at: "2026-11-27T09:49:20",
    });
    expect(seconds).toBe(218);
    expect(formatDuration(seconds)).toBe("3 分 38 秒");
    expect(formatDuration(45)).toBe("45 秒");
    expect(formatDuration(120)).toBe("2 分");
  });

  it("起止缺失时返回空", () => {
    expect(stepDuration({ name: "ingest" })).toBe(null);
    expect(formatDuration(null)).toBe("-");
  });
});
