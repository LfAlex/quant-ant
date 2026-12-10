import { describe, expect, it, vi } from "vitest";
import dayjs from "dayjs";
import {
  activeStrategyRows,
  buildDailyPipelineParams,
  buildDefinitionBody,
  buildDependencyOptions,
  buildManualRunBody,
  dateRuleText,
  defaultAutoRetryLimit,
  defaultFundFlowBackfillDays,
  definitionBackfillDays,
  definitionDependencyIds,
  definitionFundFlowBackfillDays,
  deleteTaskDefinition,
  defaultTradeDateOffset,
  formatTradeDateOffset,
  saveBacktestDefinitions,
  saveTaskDefinition,
  scheduleText,
} from "./WorkbenchPage.jsx";

describe("task strategy options", () => {
  it("keeps only active strategies for the backtest strategy picker", () => {
    expect(
      activeStrategyRows([
        { strategy_id: 1, name: "A", status: "active" },
        { strategy_id: 2, name: "B", status: "draft" },
        { strategy_id: 3, name: "C", status: "retired" },
      ]).map((row) => row.strategy_id)
    ).toEqual([1]);
    expect(activeStrategyRows(null)).toEqual([]);
  });
});

describe("task definition schedule defaults and text", () => {  it("defaults every template to trading-day T with offset zero", () => {
    expect(defaultTradeDateOffset("daily_ingest")).toBe(0);
    expect(defaultTradeDateOffset("replay_ingest")).toBe(0);
    expect(defaultTradeDateOffset("daily_pipeline")).toBe(0);
    expect(defaultTradeDateOffset("strategy_backtest")).toBe(0);
    expect(formatTradeDateOffset(0)).toBe("T");
    expect(formatTradeDateOffset(-1)).toBe("T-1");
    expect(formatTradeDateOffset(1)).toBe("T+1");
  });

  it("uses editable ingest and replay retry defaults", () => {
    expect(defaultAutoRetryLimit("daily_ingest")).toBe(3);
    expect(defaultAutoRetryLimit("replay_ingest")).toBe(0);
    expect(defaultAutoRetryLimit("daily_pipeline")).toBe(0);
  });

  it("defaults daily-pipeline fund-flow backfill to zero, including legacy definitions", () => {
    expect(defaultFundFlowBackfillDays()).toBe(0);
    expect(definitionFundFlowBackfillDays({ params: {} })).toBe(0);
  });

  it("describes daily, multi-weekday, month-day and month-end schedules", () => {
    expect(scheduleText({ schedule_type: "daily", schedule_time: "18:05:00" })).toBe("每日 18:05");
    expect(scheduleText({
      schedule_type: "weekly",
      schedule_time: "18:05:00",
      weekdays: [1, 3, 5],
    })).toBe("每周 周一、周三、周五 18:05");
    expect(scheduleText({
      schedule_type: "monthly",
      schedule_time: "09:30:00",
      month_day: 15,
    })).toBe("每月 15 日 09:30");
    expect(scheduleText({
      schedule_type: "monthly",
      schedule_time: "09:30:00",
      month_day: -1,
    })).toBe("每月 月末最后一日 09:30");
  });

  it("describes all four target-date rules without claiming closed days are skipped", () => {
    expect(dateRuleText({ date_rule: "trading_day", date_offset: 0 })).toBe("交易日 T");
    expect(dateRuleText({ date_rule: "calendar_day", date_offset: -2 })).toBe("自然日 T-2");
    expect(dateRuleText({ date_rule: "workday", date_offset: 1 })).toBe("工作日（周一至周五） T+1");
    expect(dateRuleText({ date_rule: "fixed", date_offset: 30, fixed_date: "2026-11-13" }))
      .toBe("固定日期 2026-11-13（不应用偏移）");
  });
});

describe("task definition requests", () => {
  const values = {
    name: "每日日线",
    template: "daily_ingest",
    params: { symbols: ["000001.SZ"], backfill_days: 30 },
    schedule: "weekly",
    runAt: null,
    scheduleTime: dayjs("18:00", "HH:mm"),
    dateOffset: 0,
    dateRule: "trading_day",
    fixedDate: null,
    weekdays: [1, 4],
    monthDay: null,
    autoRetryLimit: 3,
    autoRetryIntervalSeconds: 300,
    dependsOnDefinitionIds: [],
  };

  it("builds periodic fields with zero offset and ingest retry defaults", () => {
    const body = buildDefinitionBody(values);
    expect(body).toMatchObject({
      schedule_type: "weekly",
      schedule_time: "18:00:00",
      date_rule: "trading_day",
      date_offset: 0,
      weekdays: [1, 4],
      auto_retry_limit: 3,
      auto_retry_interval_seconds: 300,
      depends_on_definition_ids: [],
      params: { backfill_days: 30 },
    });
  });

  it.each(["daily_ingest", "replay_ingest", "strategy_backtest", "daily_pipeline"])(
    "submits multiple dependencies for every template: %s",
    (template) => {
      const body = buildDefinitionBody({
        ...values,
        template,
        dependsOnDefinitionIds: [12, 15],
      });

      expect(body.depends_on_definition_ids).toEqual([12, 15]);
      expect(body).not.toHaveProperty("depends_on_definition_id");
    }
  );

  it("sends an explicit empty array when clearing dependencies while editing", async () => {
    const client = { post: vi.fn(), patch: vi.fn(async () => ({})) };
    const body = buildDefinitionBody({
      ...values,
      template: "daily_pipeline",
      params: { trade_date: "2026-11-13" },
      dependsOnDefinitionIds: [],
    });

    await saveTaskDefinition(client, 34, body);

    expect(client.patch).toHaveBeenCalledWith(
      "/api/task-definitions/34",
      expect.objectContaining({ depends_on_definition_ids: [] })
    );
  });

  it("posts backtest dependencies to the backtest definition endpoint", async () => {
    const client = { post: vi.fn(async () => ({ definitions: [], tasks: [] })) };
    const body = {
      name: "依赖日线与复盘",
      schedule_type: "now",
      strategy_id: 60,
      depends_on_definition_ids: [12, 15],
    };

    await saveBacktestDefinitions(client, body);

    expect(client.post).toHaveBeenCalledWith("/api/task-definitions/backtest", body);
  });

  it("submits 30 fund-flow backfill days for a manual daily pipeline", () => {
    const params = buildDailyPipelineParams({
      periodic: false,
      mode: "manual",
      force: false,
      tradeDate: dayjs("2026-11-13"),
      fundFlowBackfillDays: 30,
    });

    const body = buildDefinitionBody({
      ...values,
      template: "daily_pipeline",
      schedule: "now",
      params,
    });

    expect(body.params).toEqual({
      mode: "manual",
      force: false,
      trade_date: "2026-11-13",
      fund_flow_backfill_days: 30,
    });
  });

  it("submits and restores fund-flow backfill days for a periodic daily pipeline", () => {
    const params = buildDailyPipelineParams({
      periodic: true,
      mode: "manual",
      force: true,
      fundFlowBackfillDays: 30,
    });

    const body = buildDefinitionBody({
      ...values,
      template: "daily_pipeline",
      schedule: "daily",
      params,
    });

    expect(body.params).toEqual({
      mode: "scheduled",
      force: true,
      fund_flow_backfill_days: 30,
    });
    expect(definitionFundFlowBackfillDays({ params: body.params })).toBe(30);
  });

  it("submits replay backfill days without changing an explicit manual range", () => {
    const params = {
      channels: ["limit_pool", "margin"],
      backfill_days: 45,
      start: "2026-11-01",
      end: "2026-11-13",
    };

    const body = buildDefinitionBody({
      ...values,
      template: "replay_ingest",
      schedule: "now",
      params,
    });

    expect(body.params).toEqual(params);
  });

  it("uses PATCH without template when editing an existing definition", async () => {
    const client = { post: vi.fn(), patch: vi.fn(async () => ({ definition_id: 12 })) };
    const body = buildDefinitionBody(values);
    const { template: _template, ...updates } = body;

    await saveTaskDefinition(client, 12, body);

    expect(client.patch).toHaveBeenCalledWith("/api/task-definitions/12", updates);
    expect(client.post).not.toHaveBeenCalled();
  });

  it("posts only target_date for a manual override and an empty body when cleared", () => {
    expect(buildManualRunBody(dayjs("2026-11-13"))).toEqual({ target_date: "2026-11-13" });
    expect(buildManualRunBody(null)).toEqual({});
    expect(buildManualRunBody(undefined)).toEqual({});
  });

  it("deletes a task definition by its stable identifier", async () => {
    const client = { del: vi.fn(async () => undefined) };

    await deleteTaskDefinition(client, 12);

    expect(client.del).toHaveBeenCalledWith("/api/task-definitions/12");
  });
});

describe("task dependency and backfill form state", () => {
  const definitions = [
    { definition_id: 11, name: "全市场日线", kind: "daily_ingest", enabled: true },
    { definition_id: 22, name: "周期复盘", kind: "replay_ingest", enabled: true },
    { definition_id: 33, name: "历史回测", kind: "strategy_backtest", enabled: false },
    { definition_id: 44, name: "日终链路", kind: "daily_pipeline", enabled: true },
  ];

  it("offers every template as a dependency and excludes the definition being edited", () => {
    const options = buildDependencyOptions(definitions, 22);

    expect(options.map((option) => option.value)).toEqual([11, 33, 44]);
    expect(options).toContainEqual({
      value: 33,
      label: "#33 历史回测 · 策略回测 · 已停用",
    });
    expect(options).toContainEqual({
      value: 44,
      label: "#44 日终链路 · 日终主链路",
    });
  });

  it("restores all existing dependency ids when editing", () => {
    const definition = { depends_on_definition_ids: [11, 33] };

    expect(definitionDependencyIds(definition)).toEqual([11, 33]);
    expect(definitionDependencyIds({})).toEqual([]);
  });

  it("defaults the backfill window to 30 days and preserves edited values including zero", () => {
    expect(definitionBackfillDays({ params: {} })).toBe(30);
    expect(definitionBackfillDays({ params: { backfill_days: 45 } })).toBe(45);
    expect(definitionBackfillDays({ params: { backfill_days: 0 } })).toBe(0);
  });
});
