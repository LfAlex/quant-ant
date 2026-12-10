import { describe, expect, it, vi } from "vitest";
import {
  buildFactorPayload,
  buildFactorsUrl,
  deleteFactorRequest,
  factorMissingText,
  factorRuleVersion,
  factorSelectLabel,
  saveFactorRequest,
  sourceTypeText,
} from "./FactorsPage.jsx";

const values = {
  name: "  manual_momentum_60  ",
  display_name: "  60 日动量  ",
  description: "  定义：过去 60 个交易日的收益动量。\n计算：按日复权收益滚动计算。  ",
  category: "tech",
  func_name: "  quant.factor.factors.momentum.momentum_20  ",
  status: "active",
  params: '{"window": 60}',
  preprocess: '["winsorize", "zscore"]',
};

describe("factor management form", () => {
  it("labels manual and system factor sources", () => {
    expect(sourceTypeText("manual")).toBe("人工维护");
    expect(sourceTypeText("system")).toBe("系统生成");
    expect(sourceTypeText(undefined)).toBe("系统生成");
  });

  it("builds a trimmed request with parsed params and preprocess", () => {
    expect(buildFactorPayload(values)).toEqual({
      name: "manual_momentum_60",
      display_name: "60 日动量",
      description: "定义：过去 60 个交易日的收益动量。\n计算：按日复权收益滚动计算。",
      category: "tech",
      func_name: "quant.factor.factors.momentum.momentum_20",
      status: "active",
      params: { window: 60 },
      preprocess: ["winsorize", "zscore"],
    });
  });

  it("rejects blank required text fields", () => {
    expect(() => buildFactorPayload({ ...values, name: "   " })).toThrow("英文因子代码不能为空");
    expect(() => buildFactorPayload({ ...values, display_name: " \n " })).toThrow("中文名称不能为空");
    expect(() => buildFactorPayload({ ...values, description: " \n " })).toThrow("详细说明不能为空");
    expect(() => buildFactorPayload({ ...values, func_name: "\t" })).toThrow("计算函数不能为空");
  });

  it("formats diagnostic options with Chinese name and English code", () => {
    expect(factorSelectLabel({ display_name: "60 日动量", name: "manual_momentum_60" }))
      .toBe("60 日动量（manual_momentum_60）");
  });

  it("rejects malformed or incorrectly shaped JSON fields", () => {
    expect(() => buildFactorPayload({ ...values, params: "{" })).toThrow("合法的 JSON 对象");
    expect(() => buildFactorPayload({ ...values, params: "[]" })).toThrow("JSON 对象");
    expect(() => buildFactorPayload({ ...values, params: "null" })).toThrow("JSON 对象");
    expect(() => buildFactorPayload({ ...values, preprocess: "{" })).toThrow("合法的 JSON 字符串数组");
    expect(() => buildFactorPayload({ ...values, preprocess: "{}" })).toThrow("JSON 字符串数组");
    expect(() => buildFactorPayload({ ...values, preprocess: "[1]" })).toThrow("JSON 字符串数组");
  });
});

describe("factor search requests", () => {
  it("omits blank queries and trims and encodes executed searches", () => {
    expect(buildFactorsUrl("")).toBe("/api/factors");
    expect(buildFactorsUrl("  \t ")).toBe("/api/factors");
    expect(buildFactorsUrl("  动量 RSI/%_?&  ")).toBe(
      "/api/factors?q=%E5%8A%A8%E9%87%8F%20RSI%2F%25_%3F%26",
    );
  });
});

describe("factor catalog metadata", () => {
  it("prefers the stored rule version and falls back to the numeric version", () => {
    expect(factorRuleVersion({ rule_version: "v3.1", version: 2 })).toBe("v3.1");
    expect(factorRuleVersion({ version: 4 })).toBe("v4");
  });

  it("joins missing-data flags or shows a dash", () => {
    expect(factorMissingText(["cyq90", "cyq70"])).toBe("cyq90、cyq70");
    expect(factorMissingText([])).toBe("-");
    expect(factorMissingText(undefined)).toBe("-");
  });
});

describe("factor management requests", () => {
  it("creates, updates and deletes factors through the CRUD routes", async () => {
    const body = buildFactorPayload(values);
    const client = {
      post: vi.fn(async () => ({ factor_id: 8 })),
      patch: vi.fn(async () => ({ factor_id: 8, version: 2 })),
      del: vi.fn(async () => undefined),
    };

    const updatedBody = {
      ...buildFactorPayload({
        ...values,
        display_name: "  90 日动量  ",
        description: "  更新后的因子说明。  ",
      }),
      params: { window: 90 },
    };

    await saveFactorRequest(client, null, body);
    await saveFactorRequest(client, 8, updatedBody);
    await deleteFactorRequest(client, 8);

    expect(client.post).toHaveBeenCalledWith("/api/factors", body);
    expect(client.patch).toHaveBeenCalledWith("/api/factors/8", updatedBody);
    expect(client.del).toHaveBeenCalledWith("/api/factors/8");
  });
});
