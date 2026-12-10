import { describe, expect, it } from "vitest";
import {
  configFromForm,
  CONDITION_JOIN_OPTIONS,
  exitRuleValidationErrors,
  latestStrategyRows,
  normalizeExitConditions,
  PREPROCESS_OPTIONS,
  TAKE_PROFIT_MODE_OPTIONS,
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

describe("configFromForm preserves fields the form does not manage", () => {
  it("keeps style, confirm, portfolio, risk and factor constraints from the base config", () => {
    const base = {
      name: "打板策略",
      style: "short_term",
      confirm: { open_gap_bounds: [-0.02, 0.05] },
      portfolio: { optimizer: "hrp", max_weight: 0.1 },
      risk: { max_position_pct: 0.2 },
      filters: { factor_min: { momentum_60: 0.5 }, industry_include: ["电子"] },
      selection: { top_n: 10 },
      backtest: { benchmark: "000905.SH" },
    };
    const config = configFromForm(
      {
        name: "打板策略",
        universe: "全A可交易",
        factors: [{ name: "momentum_60", weight: 1 }],
        filters: { board: ["主板"], st: true },
        selection: { top_n: 20, weighting: "fixed" },
        backtest: { start: null, end: null },
      },
      base
    );
    expect(config.style).toBe("short_term");
    expect(config.confirm).toEqual({ open_gap_bounds: [-0.02, 0.05] });
    expect(config.portfolio).toEqual({ optimizer: "hrp", max_weight: 0.1 });
    expect(config.risk).toEqual({ max_position_pct: 0.2 });
    expect(config.filters.factor_min).toEqual({ momentum_60: 0.5 });
    expect(config.filters.board).toEqual(["主板"]);
    expect(config.selection.top_n).toBe(20);
    expect(config.backtest.benchmark).toBe("000905.SH");
  });
});

describe("configFromForm exit rules", () => {
  const baseValues = {
    name: "退出规则",
    universe: "全A可交易",
    factors: [{ name: "momentum_60", weight: 1 }],
    filters: {},
    selection: {},
    backtest: {},
  };

  it("converts stop loss percent into decimal while keeping other rules", () => {
    const config = configFromForm({
      ...baseValues,
      exitRules: {
        enabled: true,
        stop_loss_pct: 8,
        take_profit_r: 2,
        max_holding_days: 10,
        cooldown_days: 3,
      },
    });
    expect(config.exit_rules).toEqual({
      stop_loss_mode: "pct",
      stop_lookback: 10,
      stop_loss: 0.08,
      donchian_window: 10,
      atr_stop_mult: 2,
      atr_window: 14,
      structure_lookback: 20,
      structure_stop_beta: 0.4,
      ma_break_window: 20,
      ma_break_confirm_days: 1,
      ma_break_atr_beta: 0.3,
      box_lookback: 20,
      box_break_atr_beta: 0.5,
      trailing_take_profit: "none",
      trailing_atr_mult: 2,
      take_profit_r: 2,
      max_holding_days: 10,
      cooldown_days: 3,
    });
  });

  it("keeps the candle-low structural stop mode", () => {
    const config = configFromForm({
      ...baseValues,
      exitRules: {
        enabled: true,
        stop_loss_mode: "candle_low",
        stop_lookback: 20,
        stop_loss_pct: 6,
        take_profit_r: 2,
      },
    });
    expect(config.exit_rules).toEqual({
      stop_loss_mode: "candle_low",
      stop_lookback: 20,
      stop_loss: 0.06,
      donchian_window: 10,
      atr_stop_mult: 2,
      atr_window: 14,
      structure_lookback: 20,
      structure_stop_beta: 0.4,
      ma_break_window: 20,
      ma_break_confirm_days: 1,
      ma_break_atr_beta: 0.3,
      box_lookback: 20,
      box_break_atr_beta: 0.5,
      trailing_take_profit: "none",
      trailing_atr_mult: 2,
      take_profit_r: 2,
      max_holding_days: null,
      cooldown_days: 0,
    });
  });

  it("writes the new confirmed stop and trailing modes", () => {
    const config = configFromForm({
      ...baseValues,
      exitRules: {
        enabled: true,
        stop_loss_mode: "ma_break",
        stop_loss_pct: 7,
        ma_break_window: 30,
        ma_break_confirm_days: 2,
        trailing_take_profit: "ratchet",
        trailing_atr_mult: 2.5,
        max_holding_days: 20,
        cooldown_days: 5,
      },
    });
    expect(config.exit_rules).toMatchObject({
      stop_loss_mode: "ma_break",
      stop_loss: 0.07,
      ma_break_window: 30,
      ma_break_confirm_days: 2,
      trailing_take_profit: "ratchet",
      trailing_atr_mult: 2.5,
      max_holding_days: 20,
      cooldown_days: 5,
    });
  });

  it("preserves committee fields that have no form control", () => {
    const base = {
      ...baseValues,
      exit_rules: {
        exit_stack: ["ma_break", "climax_exit"],
        climax_exit: true,
        climax_volume_ratio: 3,
      },
    };
    const config = configFromForm(
      {
        ...baseValues,
        exitRules: { enabled: true, stop_loss_mode: "ma_break", stop_loss_pct: 7 },
      },
      base
    );
    expect(config.exit_rules).toMatchObject({
      exit_stack: ["ma_break", "climax_exit"],
      climax_exit: true,
      climax_volume_ratio: 3,
    });
  });

  it("writes null when disabled and preserves the base rules when the form has no field", () => {
    expect(
      configFromForm({ ...baseValues, exitRules: { enabled: false } }).exit_rules
    ).toBeNull();
    const base = { ...baseValues, exit_rules: { stop_loss: 0.05, cooldown_days: 0 } };
    expect(configFromForm(baseValues, base).exit_rules).toEqual({
      stop_loss: 0.05,
      cooldown_days: 0,
    });
  });
});

describe("configFromForm exit condition rows", () => {
  const baseValues = {
    name: "多条件退出",
    universe: "全A可交易",
    factors: [{ name: "momentum_60", weight: 1 }],
    filters: {},
    selection: {},
    backtest: {},
  };

  it("writes condition rows with per-row joins, deduplicates, and drops legacy fields", () => {
    const config = configFromForm(
      {
        ...baseValues,
        exitRules: {
          enabled: true,
          stop_loss_conditions: [
            { mode: "pct", join: "or" },
            { mode: "ma_break", join: "or" },
            { mode: "ma_break", join: "and" },
          ],
          take_profit_conditions: [
            { mode: "fixed_r" },
            { mode: "climax_exit", join: "or" },
          ],
          stop_loss_pct: 8,
          take_profit_r: 2,
          ma_break_window: 30,
        },
      },
      {
        exit_rules: {
          stop_loss_mode: "pct",
          exit_stack: ["climax_exit"],
          climax_exit: true,
          climax_volume_ratio: 3,
        },
      }
    );
    expect(config.exit_rules).toMatchObject({
      stop_loss_conditions: [
        { mode: "pct", join: "and" },
        { mode: "ma_break", join: "or" },
      ],
      take_profit_conditions: [
        { mode: "fixed_r", join: "and" },
        { mode: "climax_exit", join: "or" },
      ],
      stop_loss: 0.08,
      take_profit_r: 2,
      climax_exit: true,
      climax_volume_ratio: 3,
      ma_break_window: 30,
    });
    expect(config.exit_rules).not.toHaveProperty("stop_loss_mode");
    expect(config.exit_rules).not.toHaveProperty("stop_loss_modes");
    expect(config.exit_rules).not.toHaveProperty("take_profit_modes");
    expect(config.exit_rules).not.toHaveProperty("exit_logic");
    expect(config.exit_rules).not.toHaveProperty("exit_stack");
  });

  it("defaults fixed R and trailing variant when the row omits them", () => {
    const config = configFromForm({
      ...baseValues,
      exitRules: {
        enabled: true,
        stop_loss_conditions: [{ mode: "pct" }],
        take_profit_conditions: [{ mode: "fixed_r" }, { mode: "trailing", join: "or" }],
        stop_loss_pct: 8,
      },
    });
    expect(config.exit_rules.take_profit_r).toBe(2);
    expect(config.exit_rules.trailing_take_profit).toBe("ratchet");
  });

  it("clears legacy take-profit controls when no take-profit row is selected", () => {
    const config = configFromForm(
      {
        ...baseValues,
        exitRules: {
          enabled: true,
          stop_loss_conditions: [{ mode: "pct" }],
          take_profit_conditions: [],
          stop_loss_pct: 8,
        },
      },
      {
        exit_rules: {
          take_profit_r: 2,
          trailing_take_profit: "ratchet",
          climax_exit: true,
        },
      }
    );
    expect(config.exit_rules).toMatchObject({
      stop_loss_conditions: [{ mode: "pct", join: "and" }],
      take_profit_r: null,
      trailing_take_profit: "none",
      climax_exit: false,
    });
    expect(config.exit_rules).not.toHaveProperty("take_profit_conditions");
  });

  it("normalizes duplicate and unknown exit condition modes", () => {
    expect(
      normalizeExitConditions(
        ["pct", "unknown", "pct", { mode: "ma_break", join: "or" }],
        [{ value: "pct" }, { value: "ma_break" }],
        "atr"
      )
    ).toEqual([
      { mode: "pct", join: "and" },
      { mode: "ma_break", join: "or" },
    ]);
    expect(normalizeExitConditions([], [{ value: "pct" }], "atr")).toEqual([
      { mode: "atr", join: "and" },
    ]);
  });

  it("allows clearing every stop row and drops the implicit percent stop", () => {
    const config = configFromForm(
      {
        ...baseValues,
        exitRules: {
          enabled: true,
          stop_loss_conditions: [],
          take_profit_conditions: [{ mode: "climax_exit" }],
          stop_loss_pct: 8,
        },
      },
      {
        exit_rules: {
          stop_loss_mode: "pct",
          stop_loss: 0.08,
          take_profit_r: 2,
        },
      }
    );
    expect(config.exit_rules.stop_loss_conditions).toEqual([]);
    expect(config.exit_rules.stop_loss).toBeNull();
    expect(config.exit_rules.take_profit_conditions).toEqual([
      { mode: "climax_exit", join: "and" },
    ]);
    expect(config.exit_rules.take_profit_r).toBeNull();
    expect(config.exit_rules.climax_exit).toBe(true);
    expect(config.exit_rules).not.toHaveProperty("stop_loss_mode");
  });
});

describe("exit rule save validation", () => {
  it("requires at least one stop and one take-profit while enabled", () => {
    expect(
      exitRuleValidationErrors({
        enabled: true,
        stop_loss_conditions: [],
        take_profit_conditions: [],
      })
    ).toEqual([
      "启用退出规则时至少需要保留一个止损条件",
      "启用退出规则时至少需要保留一个止盈条件",
    ]);
  });

  it("flags blank rows and ignores disabled rules", () => {
    expect(
      exitRuleValidationErrors({
        enabled: true,
        stop_loss_conditions: [{ mode: "pct" }, { mode: "" }],
        take_profit_conditions: [{ mode: "fixed_r" }],
      })
    ).toEqual(["第 2 条止损条件未选择方式"]);
    expect(
      exitRuleValidationErrors({
        enabled: false,
        stop_loss_conditions: [],
        take_profit_conditions: [],
      })
    ).toEqual([]);
  });
});

describe("exit condition labels", () => {
  it("shows Chinese labels for take-profit modes and row connectors", () => {
    expect(TAKE_PROFIT_MODE_OPTIONS.map((option) => option.label)).toEqual([
      "固定 R 倍数止盈",
      "跟踪止盈（保本/吊灯）",
      "爆量滞涨止盈",
    ]);
    expect(CONDITION_JOIN_OPTIONS).toEqual([
      { value: "and", label: "与（同时满足）" },
      { value: "or", label: "或（任一满足）" },
    ]);
  });
});

describe("strategy list latest versions", () => {
  it("keeps only the newest version per name and sorts by update time desc", () => {
    const rows = [
      { strategy_id: 1, name: "A", version: 1, created_at: "2026-12-05T10:00:00+08:00" },
      { strategy_id: 2, name: "A", version: 2, created_at: "2026-12-05T12:00:00+08:00" },
      { strategy_id: 3, name: "B", version: 1, created_at: "2026-12-05T11:00:00+08:00" },
      { strategy_id: 4, name: "B", version: 2, created_at: "2026-12-04T09:00:00+08:00" },
    ];
    expect(latestStrategyRows(rows).map((row) => [row.name, row.version])).toEqual([
      ["A", 2],
      ["B", 2],
    ]);
  });

  it("falls back to version and name when timestamps are equal or missing", () => {
    const rows = [
      { strategy_id: 1, name: "B", version: 1 },
      { strategy_id: 2, name: "A", version: 1 },
      { strategy_id: 3, name: "A", version: 2 },
    ];
    expect(latestStrategyRows(rows).map((row) => [row.name, row.version])).toEqual([
      ["A", 2],
      ["B", 1],
    ]);
  });
});

describe("strategy management requests", () => {  it("builds status requests without changing the strategy version", () => {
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
