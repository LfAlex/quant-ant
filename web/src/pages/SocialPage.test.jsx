import { describe, expect, it } from "vitest";
import { coverageHint, coverageSourceText, runStatus } from "./SocialPage.jsx";

describe("社区采集健康度文案", () => {
  it("未采集时明确区分「尚未采集」与「无讨论」", () => {
    expect(runStatus(null).text).toBe("尚未采集");
    expect(runStatus(null).hint).toContain("不表示市场无讨论");
    expect(runStatus({ status: "not_collected" }).text).toBe("尚未采集");
  });

  it("blocked 熔断显示疑似风控而不是市场无讨论", () => {
    const result = runStatus({ status: "degraded", blocked: 3, hint: "疑似风控熔断" });
    expect(result.text).toBe("疑似风控熔断");
    expect(result.type).toBe("warning");
  });

  it("抓过且无新帖时显示 empty", () => {
    expect(runStatus({ status: "empty", hint: "" }).text).toBe("当日无新讨论");
  });

  it("未知状态回落到尚未采集，不崩", () => {
    expect(runStatus({ status: "mystery" }).text).toBe("尚未采集");
  });
});

describe("个股热帖空结果提示", () => {
  it("未选股时引导用户搜索", () => {
    expect(coverageHint("", null)).toContain("搜索并选择个股");
  });

  it("不在采集范围时说明原因和范围", () => {
    const hint = coverageHint("600519.SH", {
      post_count: 0,
      in_universe: false,
      sources: [],
    });
    expect(hint).toContain("不在社区采集范围");
    expect(hint).toContain("排除首板");
  });

  it("在采集范围内但无讨论时给出来源", () => {
    const hint = coverageHint("603960.SH", {
      post_count: 0,
      in_universe: true,
      sources: ["watchlist", "hot_rank"],
    });
    expect(hint).toContain("自选、热榜");
    expect(hint).toContain("还没有采集到讨论");
  });

  it("有历史讨论时提示总量", () => {
    expect(
      coverageHint("603960.SH", { post_count: 12, in_universe: true, sources: [] })
    ).toContain("累计讨论 12 条");
  });

  it("来源标签缺省回落原始值", () => {
    expect(coverageSourceText(["watchlist", "mystery_source"])).toBe("自选、mystery_source");
    expect(coverageSourceText(null)).toBe("");
  });
});
