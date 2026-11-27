import { describe, expect, it } from "vitest";
import {
  configFromForm,
  PREPROCESS_OPTIONS,
  strategyDeleteUrl,
  strategyFactorFilterOption,
  strategyFactorOptions,
  strategyIndustryOptions,
  strategyStatusLabel,
  strategyStatusRequest,
  strategyStatusText,
} from "./StrategyPage.jsx";

describe("strategy factor autocomplete", () => {
  const [option] = strategyFactorOptions([
    { name: "momentum_60", display_name: "60 日动量", category: "tech" },
  ]);

  it("keeps the English factor name as the value and shows both names", () => {
    expect(option).toEqual({
      value: "momentum_60",
      label: "60 日动量（momentum_60） · tech",
    });
  });

  it("matches Chinese and English searches case-insensitively", () => {
    expect(strategyFactorFilterOption("动量", option)).toBe(true);
    expect(strategyFactorFilterOption("MOMENTUM", option)).toBe(true);
    expect(strategyFactorFilterOption("tech", option)).toBe(true);
    expect(strategyFactorFilterOption("波动率", option)).toBe(false);
  });
});

describe("strategy industry options", () => {
  it("shows the full sorted list and preserves saved values without duplicates", () => {
    expect(strategyIndustryOptions(["银行", "电子", "银行"], ["旧行业", "电子"], null)).toEqual([
      { value: "电子", label: "电子" },
      { value: "旧行业", label: "旧行业" },
      { value: "银行", label: "银行" },
    ]);
  });
});

describe("strategy preprocess labels", () => {
  it("shows Chinese labels while preserving the persisted English keys", () => {
    expect(PREPROCESS_OPTIONS).toEqual([
      { value: "winsorize", label: "MAD 去极值" },
      { value: "zscore", label: "Z-score 标准化" },
      { value: "negate", label: "取反" },
      { value: "fill_nan_median", label: "截面中位数填充" },
      { value: "neutralize_industry", label: "行业中性化" },
      { value: "neutralize_size", label: "市值中性化" },
    ]);
    const config = configFromForm({
      name: "中文显示测试",
      factors: [{ name: "momentum_60", weight: 0.2, pre: ["zscore", "negate"] }],
      filters: {},
      selection: {},
      backtest: {},
    });
    expect(config.factors).toEqual([
      { name: "momentum_60", weight: 0.2, pre: ["zscore", "negate"] },
    ]);
  });
});

describe("strategy management requests", () => {
  it("builds status requests without changing the strategy version", () => {
    expect(strategyStatusRequest(7, "active")).toEqual({
      path: "/api/strategies/7/status",
      body: { status: "active" },
    });
    expect(strategyStatusRequest(8, "retired")).toEqual({
      path: "/api/strategies/8/status",
      body: { status: "retired" },
    });
  });

  it("builds a delete URL for one strategy version", () => {
    expect(strategyDeleteUrl(7)).toBe("/api/strategies/7");
  });

  it("maps active, draft and retired to activation labels", () => {
    expect(strategyStatusText("active")).toBe("已激活");
    expect(strategyStatusText("draft")).toBe("未激活");
    expect(strategyStatusText("retired")).toBe("未激活");
    expect(strategyStatusLabel("active")).toBe("已激活（active）");
    expect(strategyStatusLabel("draft")).toBe("未激活（draft）");
    expect(strategyStatusLabel("retired")).toBe("未激活（retired）");
  });
});
