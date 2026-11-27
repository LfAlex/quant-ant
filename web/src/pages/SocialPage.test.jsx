import { describe, expect, it } from "vitest";
import { runStatus } from "./SocialPage.jsx";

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
