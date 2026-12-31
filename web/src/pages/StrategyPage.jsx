import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Divider,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { PlusOutlined, QuestionCircleOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";
import LineageModal from "../components/LineageModal.jsx";
import OriginBadge from "../components/OriginBadge.jsx";
import WalkForwardPanel from "../components/WalkForwardPanel.jsx";

const STATUS_OPTIONS = [
  { value: "draft", label: "draft（草稿）" },
  { value: "active", label: "active（生效）" },
  { value: "retired", label: "retired（退役）" },
];

const STATUS_COLORS = { draft: "default", active: "success", retired: "warning" };

export function strategyStatusRequest(strategyId, status) {
  return {
    path: `/api/strategies/${strategyId}/status`,
    body: { status },
  };
}

export function strategyDeleteUrl(strategyId) {
  return `/api/strategies/${strategyId}`;
}

export function strategyStatusText(status) {
  return status === "active" ? "已激活" : "未激活";
}

export function strategyStatusLabel(status) {
  return `${strategyStatusText(status)}（${status}）`;
}

// 列表只展示每个策略名的最新版本，按更新时间（该版本的保存时间）倒序
export function latestStrategyRows(rows) {
  const byName = new Map();
  (Array.isArray(rows) ? rows : []).forEach((row) => {
    if (!row?.name) {
      return;
    }
    const current = byName.get(row.name);
    if (!current || Number(row.version) > Number(current.version)) {
      byName.set(row.name, row);
    }
  });
  return [...byName.values()].sort((left, right) => {
    const leftTime = Date.parse(left.created_at || "") || 0;
    const rightTime = Date.parse(right.created_at || "") || 0;
    if (leftTime !== rightTime) {
      return rightTime - leftTime;
    }
    const versionDiff = Number(right.version || 0) - Number(left.version || 0);
    if (versionDiff !== 0) {
      return versionDiff;
    }
    return String(left.name).localeCompare(String(right.name), "zh-Hans-CN");
  });
}

const BOARD_OPTIONS = ["主板", "创业板", "科创板", "北交所"].map((value) => ({
  value,
  label: value,
}));

const WEIGHTING_OPTIONS = [
  { value: "fixed", label: "固定权重" },
  { value: "equal", label: "等权" },
  // 生产链路未传 forward_returns，选它会静默退化为固定权重，先禁用避免误导。
  { value: "ic_weighted", label: "IC 加权（暂未启用）", disabled: true },
];

const DEAL_OPTIONS = [
  { value: "T1_open", label: "T+1 开盘" },
  { value: "current_bar", label: "当根 K 线" },
];

export const STOP_LOSS_MODE_OPTIONS = [
  { value: "pct", label: "百分比止损" },
  { value: "candle_low", label: "前侧阳线低点" },
  { value: "donchian_10", label: "唐奇安低点（海龟离场）" },
  { value: "atr", label: "ATR 波动止损" },
  { value: "structure", label: "结构低点止损" },
  { value: "ma_break", label: "跌破均线止损" },
  { value: "box_break", label: "跌破箱体下沿" },
];

export const TRAILING_PROFIT_OPTIONS = [
  { value: "none", label: "不启用" },
  { value: "breakeven", label: "1R 后保本" },
  { value: "atr", label: "ATR 吊灯跟踪" },
  { value: "ratchet", label: "1R 保本 / 2R 吊灯跟踪" },
];

export const TAKE_PROFIT_MODE_OPTIONS = [
  { value: "fixed_r", label: "固定 R 倍数止盈" },
  { value: "trailing", label: "跟踪止盈（保本/吊灯）" },
  { value: "climax_exit", label: "爆量滞涨止盈" },
];

export const CONDITION_JOIN_OPTIONS = [
  { value: "and", label: "与（同时满足）" },
  { value: "or", label: "或（任一满足）" },
];

const TRAILING_HELP = {
  none: "固定 R 止盈仍可在左侧配置",
  breakeven: "浮盈达到 1R 后，止损上移至成本（次日生效）",
  atr: "止损 = 入场后最高价 − N×ATR，只上移不下移",
  ratchet: "浮盈 1R 上移至成本，2R 后切吊灯跟踪；只上移不下移",
};

const EXIT_MODE_HELP = {
  pct: "按持仓均价的固定百分比止损；同时作为固定 R 止盈的 1R 基准。",
  candle_low: "以买入前最近一根阳线的低点作为止损参考，找不到阳线时用百分比兜底。",
  donchian_10: "海龟离场：收盘跌破前 N 日最低价，次日开盘卖出。",
  atr: "入场价减去 N 倍 ATR 作为止损，波动越大止损越宽；ATR 不足时回退百分比。",
  structure: "用入场前的结构低点再留 ATR 缓冲作为止损，避免刚启动就被震出。",
  ma_break: "收盘跌破均线（可留 ATR 缓冲）并满足确认天数后，次日开盘卖出。",
  box_break: "收盘跌破箱体下沿（可留 ATR 缓冲）后，次日开盘卖出，过滤盘中假摔。",
  fixed_r: "以 1R（成本与止损价之差）为基准，浮盈达到 N 倍 R 时止盈。",
  trailing: "浮盈达标后把止损上移：1R 保本，或按最高价回撤 N×ATR 吊灯跟踪，只上移不下移。",
  climax_exit: "出现爆量滞涨或顶背驰时止盈；量比、成交量 z-score 等参数沿用高级字段。",
};

export const PREPROCESS_OPTIONS = [
  { value: "winsorize", label: "MAD 去极值" },
  { value: "zscore", label: "Z-score 标准化" },
  { value: "negate", label: "取反" },
  { value: "fill_nan_median", label: "截面中位数填充" },
  { value: "neutralize_industry", label: "行业中性化" },
  { value: "neutralize_size", label: "市值中性化" },
];

const PREPROCESS_HELP = (
  <div style={{ maxWidth: 430 }}>
    <div>在每个交易日截面上，按所选先后顺序处理当前因子，处理后再按权重合成分数。</div>
    <div style={{ marginTop: 6 }}>用于去极值、统一量纲、调整方向、填补缺失及剔除行业/市值影响；不会修改原始行情，也不是股票池过滤。</div>
    <div style={{ marginTop: 6 }}>例如：MAD 去极值 → Z-score 标准化 → 行业中性化。顺序会影响结果。</div>
  </div>
);

export function strategyFactorOptions(factors) {
  return factors.map((factor) => ({
    value: factor.name,
    label: `${factor.display_name}（${factor.name}） · ${factor.category}`,
  }));
}

export function strategyFactorFilterOption(input, option) {
  return String(option?.label ?? option?.value ?? "")
    .toLowerCase()
    .includes(input.trim().toLowerCase());
}

export function strategyIndustryOptions(industries, ...selectedGroups) {
  const names = [industries, ...selectedGroups]
    .flatMap((group) => Array.isArray(group) ? group : [])
    .filter(Boolean);
  return [...new Set(names)]
    .sort((left, right) => left.localeCompare(right, "zh-CN"))
    .map((value) => ({ value, label: value }));
}

function defaultConfig(name = "新策略") {
  return {
    name,
    universe: "全A可交易",
    factors: [],
    filters: {
      board: null,
      st: false,
      suspend: false,
      limit: false,
      mktcap: null,
      industry_exclude: [],
      industry_include: null,
      roe_min: null,
      debt_ratio_max: null,
    },
    selection: {
      top_n: 30,
      max_weight: 1.0,
      turnover_cap: null,
      weighting: "fixed",
      ic_lookback_days: 60,
    },
    exit_rules: null,
    backtest: {
      start: "2019-01-01",
      end: "2025-12-31",
      benchmark: "000300.SH",
      deal: "T1_open",
      fee: 1.0,
      stamp: 0.0005,
      slippage: 0.001,
      participation_cap: 0.1,
      initial_cash: 1000000,
    },
  };
}

function cleanObject(value) {
  if (Array.isArray(value)) {
    return value.map(cleanObject);
  }
  if (value && typeof value === "object" && !dayjs.isDayjs(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, cleanObject(item)])
    );
  }
  return value;
}

function uniqueModes(value) {
  return [...new Set((Array.isArray(value) ? value : []).filter(Boolean))];
}

export function normalizeExitConditions(value, options, fallbackMode) {
  const allowed = new Set(options.map((option) => option.value));
  const conditions = [];
  (Array.isArray(value) ? value : []).forEach((item) => {
    const mode = typeof item === "string" ? item : item?.mode;
    if (!allowed.has(mode) || conditions.some((condition) => condition.mode === mode)) {
      return;
    }
    conditions.push({
      mode,
      join: conditions.length === 0 ? "and" : item?.join === "or" ? "or" : "and",
    });
  });
  if (conditions.length === 0 && fallbackMode) {
    conditions.push({ mode: fallbackMode, join: "and" });
  }
  return conditions;
}

// 保存时校验：启用退出规则后止损、止盈各至少保留一条；加载历史配置不走这里
export function exitRuleValidationErrors(exitRules) {
  if (!exitRules?.enabled) {
    return [];
  }
  const rowsOf = (value) =>
    (Array.isArray(value) ? value : []).filter(
      (condition) => condition && typeof condition === "object" && "mode" in condition
    );
  const errors = [];
  const checkGroup = (rows, label, options) => {
    const blankIndex = rows.findIndex((condition) => !condition.mode);
    if (blankIndex >= 0) {
      errors.push(`第 ${blankIndex + 1} 条${label}条件未选择方式`);
      return;
    }
    if (normalizeExitConditions(rows, options).length === 0) {
      errors.push(`启用退出规则时至少需要保留一个${label}条件`);
    }
  };
  checkGroup(rowsOf(exitRules.stop_loss_conditions), "止损", STOP_LOSS_MODE_OPTIONS);
  checkGroup(
    rowsOf(exitRules.take_profit_conditions),
    "止盈",
    TAKE_PROFIT_MODE_OPTIONS
  );
  return errors;
}

function legacyConditionList(modes, logic) {
  return uniqueModes(modes).map((mode, index) => ({
    mode,
    join: index === 0 || logic === "all" ? "and" : "or",
  }));
}

export function configFromForm(values, base = {}) {
  const filters = values.filters || {};
  const selection = values.selection || {};
  const backtest = values.backtest || {};
  const exitRules = values.exitRules;
  const stopLossPct = Number(exitRules?.stop_loss_pct);
  const usesExitConditions =
    exitRules !== undefined &&
    (Array.isArray(exitRules.stop_loss_conditions) ||
      Array.isArray(exitRules.take_profit_conditions));
  const legacyStopMode = exitRules?.stop_loss_mode || base.exit_rules?.stop_loss_mode || "pct";
  let exitRulesConfig = null;
  if (exitRules === undefined) {
    exitRulesConfig = base.exit_rules ?? null;
  } else if (exitRules.enabled) {
    const commonRules = {
      stop_lookback:
        exitRules.stop_lookback === null || exitRules.stop_lookback === undefined
          ? 10
          : Number(exitRules.stop_lookback),
      stop_loss:
        exitRules.stop_loss_pct === null || exitRules.stop_loss_pct === undefined
          ? null
          : Number((stopLossPct / 100).toFixed(4)),
      donchian_window: Number(exitRules.donchian_window ?? 10),
      atr_stop_mult: Number(exitRules.atr_stop_mult ?? 2),
      atr_window: Number(exitRules.atr_window ?? 14),
      structure_lookback: Number(exitRules.structure_lookback ?? 20),
      structure_stop_beta: Number(exitRules.structure_stop_beta ?? 0.4),
      ma_break_window: Number(exitRules.ma_break_window ?? 20),
      ma_break_confirm_days: Number(exitRules.ma_break_confirm_days ?? 1),
      ma_break_atr_beta: Number(exitRules.ma_break_atr_beta ?? 0.3),
      box_lookback: Number(exitRules.box_lookback ?? 20),
      box_break_atr_beta: Number(exitRules.box_break_atr_beta ?? 0.5),
      trailing_atr_mult: Number(exitRules.trailing_atr_mult ?? 2),
      max_holding_days: exitRules.max_holding_days ?? null,
      cooldown_days: exitRules.cooldown_days ?? 0,
    };
    if (usesExitConditions) {
      const stopConditions = normalizeExitConditions(
        exitRules.stop_loss_conditions,
        STOP_LOSS_MODE_OPTIONS
      );
      const takeProfitConditions = normalizeExitConditions(
        exitRules.take_profit_conditions,
        TAKE_PROFIT_MODE_OPTIONS
      );
      const hasPctStop = stopConditions.some((condition) => condition.mode === "pct");
      const takeProfitModes = takeProfitConditions.map((condition) => condition.mode);
      const trailingMode = exitRules.trailing_take_profit || "none";
      exitRulesConfig = {
        ...(base.exit_rules || {}),
        ...commonRules,
        // 删除行后整组可以为空；保存校验会要求止损、止盈各至少保留一条
        stop_loss_conditions: stopConditions,
        // 每行一条条件，行间 and/or 由 join 表达；删除旧的多选/组级逻辑字段
        take_profit_conditions:
          takeProfitConditions.length > 0 ? takeProfitConditions : null,
        // 没有百分比止损行时不保留隐式百分比，避免删行后仍悄悄按百分比止损
        stop_loss: hasPctStop ? commonRules.stop_loss : null,
        // 选中跟踪止盈但还没选具体方式时按 ratchet 兜底，避免保存后被校验拒绝
        trailing_take_profit: takeProfitModes.includes("trailing")
          ? trailingMode !== "none"
            ? trailingMode
            : "ratchet"
          : "none",
        take_profit_r: takeProfitModes.includes("fixed_r")
          ? exitRules.take_profit_r ?? 2
          : null,
        climax_exit: takeProfitModes.includes("climax_exit"),
      };
      delete exitRulesConfig.stop_loss_mode;
      delete exitRulesConfig.stop_loss_modes;
      delete exitRulesConfig.take_profit_modes;
      delete exitRulesConfig.exit_logic;
      delete exitRulesConfig.exit_stack;
      if (exitRulesConfig.take_profit_conditions === null) {
        delete exitRulesConfig.take_profit_conditions;
      }
    } else {
      exitRulesConfig = {
        ...(base.exit_rules || {}),
        ...commonRules,
        stop_loss_mode: legacyStopMode,
        trailing_take_profit: exitRules.trailing_take_profit || "none",
        take_profit_r: exitRules.take_profit_r ?? null,
      };
    }
  }
  const mktcap = filters.mktcap;
  const mktcapValue =
    Array.isArray(mktcap) && mktcap[0] !== null && mktcap[0] !== undefined &&
    mktcap[1] !== null && mktcap[1] !== undefined
      ? [Number(mktcap[0]), Number(mktcap[1])]
      : null;
  return cleanObject({
    // 表单只覆盖它管理的字段；style/confirm/portfolio/risk/factor_min/max 等
    // 不在表单里的配置必须从 base 原样保留，否则一次普通编辑就会丢配置。
    ...base,
    name: (values.name || "").trim(),
    universe: values.universe,
    factors: (values.factors || []).map((item) => ({
      name: item?.name,
      weight: item?.weight === undefined ? undefined : Number(item.weight),
      pre: item?.pre || [],
    })),
    filters: {
      ...(base.filters || {}),
      board: filters.board && filters.board.length > 0 ? filters.board : null,
      st: Boolean(filters.st),
      suspend: Boolean(filters.suspend),
      limit: Boolean(filters.limit),
      mktcap: mktcapValue,
      industry_exclude: filters.industry_exclude || [],
      industry_include:
        filters.industry_include && filters.industry_include.length > 0
          ? filters.industry_include
          : null,
      roe_min: filters.roe_min ?? null,
      debt_ratio_max: filters.debt_ratio_max ?? null,
    },
    selection: {
      ...(base.selection || {}),
      top_n: selection.top_n,
      max_weight: selection.max_weight,
      turnover_cap: selection.turnover_cap ?? null,
      weighting: selection.weighting,
      ic_lookback_days: selection.ic_lookback_days,
    },
    backtest: {
      ...(base.backtest || {}),
      start: backtest.start ? backtest.start.format("YYYY-MM-DD") : base.backtest?.start,
      end: backtest.end ? backtest.end.format("YYYY-MM-DD") : base.backtest?.end,
      benchmark: backtest.benchmark ?? base.backtest?.benchmark,
      deal: backtest.deal ?? base.backtest?.deal,
      fee: backtest.fee ?? base.backtest?.fee,
      stamp: backtest.stamp ?? base.backtest?.stamp,
      slippage: backtest.slippage ?? base.backtest?.slippage,
      participation_cap: backtest.participation_cap ?? base.backtest?.participation_cap,
      initial_cash: backtest.initial_cash ?? base.backtest?.initial_cash,
    },
    exit_rules: exitRulesConfig,
  });
}

function formValuesFromConfig(config) {
  const exitRules = config.exit_rules;
  const stopConditions = Array.isArray(exitRules?.stop_loss_conditions)
    ? normalizeExitConditions(exitRules.stop_loss_conditions, STOP_LOSS_MODE_OPTIONS)
    : Array.isArray(exitRules?.stop_loss_modes)
      ? legacyConditionList(exitRules.stop_loss_modes, exitRules.exit_logic)
      : [{ mode: exitRules?.stop_loss_mode || "pct", join: "and" }];
  const takeProfitConditions = Array.isArray(exitRules?.take_profit_conditions)
    ? normalizeExitConditions(exitRules.take_profit_conditions, TAKE_PROFIT_MODE_OPTIONS)
    : Array.isArray(exitRules?.take_profit_modes)
      ? legacyConditionList(exitRules.take_profit_modes, exitRules.exit_logic)
      : legacyConditionList(
          [
            exitRules?.take_profit_r !== null &&
            exitRules?.take_profit_r !== undefined
              ? "fixed_r"
              : null,
            exitRules?.trailing_take_profit &&
            exitRules.trailing_take_profit !== "none"
              ? "trailing"
              : null,
            exitRules?.climax_exit ? "climax_exit" : null,
          ],
          "any"
        );
  return {
    ...config,
    filters: { ...config.filters, mktcap: config.filters?.mktcap ?? null },
    backtest: {
      ...config.backtest,
      start: config.backtest?.start ? dayjs(config.backtest.start) : undefined,
      end: config.backtest?.end ? dayjs(config.backtest.end) : undefined,
    },
    exitRules: {
      enabled: Boolean(exitRules),
      stop_loss_conditions: stopConditions,
      take_profit_conditions: takeProfitConditions,
      stop_lookback: exitRules?.stop_lookback ?? 10,
      stop_loss_pct:
        exitRules?.stop_loss === null || exitRules?.stop_loss === undefined
          ? null
          : Number((exitRules.stop_loss * 100).toFixed(2)),
      donchian_window: exitRules?.donchian_window ?? 10,
      atr_stop_mult: exitRules?.atr_stop_mult ?? 2,
      atr_window: exitRules?.atr_window ?? 14,
      structure_lookback: exitRules?.structure_lookback ?? 20,
      structure_stop_beta: exitRules?.structure_stop_beta ?? 0.4,
      ma_break_window: exitRules?.ma_break_window ?? 20,
      ma_break_confirm_days: exitRules?.ma_break_confirm_days ?? 1,
      ma_break_atr_beta: exitRules?.ma_break_atr_beta ?? 0.3,
      box_lookback: exitRules?.box_lookback ?? 20,
      box_break_atr_beta: exitRules?.box_break_atr_beta ?? 0.5,
      trailing_take_profit: exitRules?.trailing_take_profit || "none",
      trailing_atr_mult: exitRules?.trailing_atr_mult ?? 2,
      take_profit_r: exitRules?.take_profit_r ?? null,
      max_holding_days: exitRules?.max_holding_days ?? null,
      cooldown_days: exitRules?.cooldown_days ?? 0,
    },
  };
}

function MktcapRange({ value, onChange }) {
  const current = Array.isArray(value) ? value : [null, null];
  const update = (index, next) => {
    const copy = [...current];
    copy[index] = next;
    onChange?.(copy);
  };
  return (
    <Space.Compact style={{ width: "100%" }}>
      <InputNumber
        min={0}
        placeholder="下限"
        value={current[0]}
        onChange={(next) => update(0, next)}
        style={{ width: "50%" }}
      />
      <InputNumber
        min={0}
        placeholder="上限"
        value={current[1]}
        onChange={(next) => update(1, next)}
        style={{ width: "50%" }}
      />
    </Space.Compact>
  );
}

function HiddenField() {
  return null;
}

function ExitConditionRows({
  title,
  hint,
  basePath,
  conditions,
  options,
  disabled,
  addPlaceholder,
  selectPlaceholder,
  onChange,
  renderParams,
}) {
  // 保留「已点 + 但还没选类型」的空白行；过滤掉 antd 删除行后残留的 join 子字段
  const rows = (conditions || []).filter(
    (condition) =>
      condition && typeof condition === "object" && "mode" in condition
  );
  const usedModes = new Set(rows.map((condition) => condition.mode).filter(Boolean));
  const addOptions = options.filter((option) => !usedModes.has(option.value));
  const update = (next) => onChange?.(next);
  const add = () => {
    update([...rows, { mode: "", join: rows.length === 0 ? "and" : "or" }]);
  };
  return (
    <Space direction="vertical" size={10} style={{ width: "100%" }}>
      {/* 注册整个条件数组，保证 useWatch 在行内 Form.Item 出现前也能收到值 */}
      <Form.Item name={basePath} hidden>
        <HiddenField />
      </Form.Item>
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <Typography.Text strong>{title}</Typography.Text>
        {addOptions.length > 0 ? (
          <Tooltip title={addPlaceholder}>
            <Button
              size="small"
              type="dashed"
              icon={<PlusOutlined />}
              disabled={disabled}
              aria-label={addPlaceholder}
              onClick={add}
            />
          </Tooltip>
        ) : null}
        {hint ? (
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {hint}
          </Typography.Text>
        ) : null}
      </div>
      {rows.map((condition, index) => (
        <div key={`${basePath.join(".")}-${condition.mode || "new"}-${index}`}>
          {index > 0 ? (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                margin: "0 0 8px 16px",
              }}
            >
              <Form.Item name={[...basePath, index, "join"]} noStyle>
                <Select
                  size="small"
                  disabled={disabled}
                  options={CONDITION_JOIN_OPTIONS}
                  style={{ width: 170 }}
                />
              </Form.Item>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                与上一条条件的关系（或开启新的一组）
              </Typography.Text>
            </div>
          ) : null}
          <Card size="small" style={{ background: "#fafafa" }}>
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: 8,
                flexWrap: "wrap",
              }}
            >
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                条件 {index + 1}
              </Typography.Text>
              <Select
                disabled={disabled}
                value={condition.mode || undefined}
                placeholder={selectPlaceholder}
                options={options.map((option) => ({
                  ...option,
                  disabled: option.value !== condition.mode && usedModes.has(option.value),
                }))}
                onChange={(mode) =>
                  update(
                    rows.map((item, itemIndex) =>
                      itemIndex === index ? { ...item, mode } : item
                    )
                  )
                }
                style={{ width: 220 }}
              />
              <Button
                size="small"
                danger
                disabled={disabled}
                onClick={() => update(rows.filter((_, itemIndex) => itemIndex !== index))}
              >
                删除
              </Button>
            </div>
            {condition.mode && EXIT_MODE_HELP[condition.mode] ? (
              <Typography.Paragraph
                type="secondary"
                style={{ margin: "8px 0 0", fontSize: 12 }}
              >
                {EXIT_MODE_HELP[condition.mode]}
              </Typography.Paragraph>
            ) : null}
            {condition.mode ? (
              <div style={{ marginTop: 10 }}>
                {renderParams ? renderParams(condition.mode) : null}
              </div>
            ) : null}
          </Card>
        </div>
      ))}
    </Space>
  );
}

export default function StrategyPage() {
  const [form] = Form.useForm();
  const navigate = useNavigate();
  const [strategies, setStrategies] = useState([]);
  const [currentId, setCurrentId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [status, setStatus] = useState("draft");
  const [jsonText, setJsonText] = useState(() => JSON.stringify(defaultConfig(), null, 2));
  const [jsonError, setJsonError] = useState(null);
  const [saveErrors, setSaveErrors] = useState(null);
  const [saving, setSaving] = useState(false);
  const [factors, setFactors] = useState([]);
  const [industries, setIndustries] = useState([]);
  const [cloneOpen, setCloneOpen] = useState(false);
  const [cloneId, setCloneId] = useState(null);
  const [cloneName, setCloneName] = useState("");
  const [cloning, setCloning] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyName, setHistoryName] = useState(null);
  const [statusFilter, setStatusFilter] = useState("all");
  const [originFilter, setOriginFilter] = useState("all");
  const [aiFactorFilter, setAiFactorFilter] = useState("all");
  const [listLoading, setListLoading] = useState(false);
  const [rowActionId, setRowActionId] = useState(null);
  const [editorOpen, setEditorOpen] = useState(false);

  const factorsValue = Form.useWatch("factors", form) || [];
  const industryExcludeValue = Form.useWatch(["filters", "industry_exclude"], form) || [];
  const industryIncludeValue = Form.useWatch(["filters", "industry_include"], form) || [];
  const exitRulesEnabled = Form.useWatch(["exitRules", "enabled"], form);
  const exitStopConditions =
    Form.useWatch(["exitRules", "stop_loss_conditions"], form) || [];
  const exitTakeProfitConditions =
    Form.useWatch(["exitRules", "take_profit_conditions"], form) || [];
  const exitTrailingMode =
    Form.useWatch(["exitRules", "trailing_take_profit"], form) || "none";
  const hasTakeProfitMode = (mode) =>
    Array.isArray(exitTakeProfitConditions) &&
    exitTakeProfitConditions.some((condition) => condition?.mode === mode);

  useEffect(() => {
    if (!exitRulesEnabled) {
      return;
    }
    if (
      hasTakeProfitMode("trailing") &&
      (form.getFieldValue(["exitRules", "trailing_take_profit"]) || "none") === "none"
    ) {
      form.setFieldValue(["exitRules", "trailing_take_profit"], "ratchet");
    }
    if (
      hasTakeProfitMode("fixed_r") &&
      !form.getFieldValue(["exitRules", "take_profit_r"])
    ) {
      form.setFieldValue(["exitRules", "take_profit_r"], 2);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [exitTakeProfitConditions, exitRulesEnabled]);

  const exitInputProps = { disabled: !exitRulesEnabled, style: { width: "100%" } };
  const renderStopParams = (mode) => {
    if (mode === "pct") {
      return (
        <Row gutter={12}>
          <Col xs={12} md={6}>
            <Form.Item
              name={["exitRules", "stop_loss_pct"]}
              label="止损（%）"
              extra="按持仓均价的固定百分比止损；也是固定 R 止盈的 1R 基准"
              rules={[{ required: true, message: "百分比止损需要填写止损（%）" }]}
            >
              <InputNumber min={0.01} max={50} step={0.5} {...exitInputProps} placeholder="如 8" />
            </Form.Item>
          </Col>
        </Row>
      );
    }
    return (
      <Row gutter={12}>
        {mode === "candle_low" ? (
          <Col xs={12} md={6}>
            <Form.Item name={["exitRules", "stop_lookback"]} label="阳线回看（根）" extra="向前查找的日 K 数">
              <InputNumber min={1} max={60} {...exitInputProps} />
            </Form.Item>
          </Col>
        ) : null}
        {mode === "donchian_10" ? (
          <Col xs={12} md={6}>
            <Form.Item name={["exitRules", "donchian_window"]} label="唐奇安回看（日）" extra="不含昨日">
              <InputNumber min={2} max={120} {...exitInputProps} />
            </Form.Item>
          </Col>
        ) : null}
        {mode === "atr" ? (
          <>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "atr_window"]} label="ATR 窗口（日）">
                <InputNumber min={5} max={120} {...exitInputProps} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "atr_stop_mult"]} label="ATR 止损倍数" extra="短线约 1.5、波段约 2.5">
                <InputNumber min={0.1} max={10} step={0.1} {...exitInputProps} />
              </Form.Item>
            </Col>
          </>
        ) : null}
        {mode === "structure" ? (
          <>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "structure_lookback"]} label="结构回看（日）">
                <InputNumber min={2} max={120} {...exitInputProps} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "structure_stop_beta"]} label="结构缓冲（ATR β）">
                <InputNumber min={0} max={1} step={0.1} {...exitInputProps} />
              </Form.Item>
            </Col>
          </>
        ) : null}
        {mode === "ma_break" ? (
          <>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "ma_break_window"]} label="均线周期（日）">
                <InputNumber min={2} max={250} {...exitInputProps} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "ma_break_confirm_days"]} label="确认天数">
                <InputNumber min={1} max={10} {...exitInputProps} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "ma_break_atr_beta"]} label="均线 ATR 缓冲（β）" extra="0 表示只看均线">
                <InputNumber min={0} max={2} step={0.1} {...exitInputProps} />
              </Form.Item>
            </Col>
          </>
        ) : null}
        {mode === "box_break" ? (
          <>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "box_lookback"]} label="箱体回看（日）">
                <InputNumber min={2} max={250} {...exitInputProps} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "box_break_atr_beta"]} label="箱底 ATR 缓冲（β）" extra="0 表示只看箱体下沿">
                <InputNumber min={0} max={2} step={0.1} {...exitInputProps} />
              </Form.Item>
            </Col>
          </>
        ) : null}
      </Row>
    );
  };
  const renderTakeProfitParams = (mode) => {
    if (mode === "fixed_r") {
      return (
        <Row gutter={12}>
          <Col xs={12} md={6}>
            <Form.Item
              name={["exitRules", "take_profit_r"]}
              label="止盈（R 倍数）"
              rules={[{ required: true, message: "固定 R 止盈需要填写 R 倍数" }]}
            >
              <InputNumber min={0.1} max={20} step={0.5} {...exitInputProps} placeholder="如 2" />
            </Form.Item>
          </Col>
        </Row>
      );
    }
    if (mode === "trailing") {
      return (
        <Row gutter={12}>
          <Col xs={12} md={6}>
            <Form.Item
              name={["exitRules", "trailing_take_profit"]}
              label="跟踪止盈方式"
              extra={TRAILING_HELP[exitTrailingMode]}
            >
              <Select
                disabled={!exitRulesEnabled}
                options={TRAILING_PROFIT_OPTIONS.filter((option) => option.value !== "none")}
              />
            </Form.Item>
          </Col>
          {exitTrailingMode === "atr" || exitTrailingMode === "ratchet" ? (
            <Col xs={12} md={6}>
              <Form.Item name={["exitRules", "trailing_atr_mult"]} label="吊灯 ATR 倍数">
                <InputNumber min={0.1} max={10} step={0.1} {...exitInputProps} />
              </Form.Item>
            </Col>
          ) : null}
        </Row>
      );
    }
    if (mode === "climax_exit") {
      return (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          爆量滞涨/顶背驰参数沿用高级字段（量比、成交量 z-score），此处无需填写。
        </Typography.Text>
      );
    }
    return null;
  };
  const updateExitConditions = (path, next) => {
    form.setFieldValue(["exitRules", path], next);
    // setFieldValue 不触发 onValuesChange，手动同步一次右侧 JSON
    handleFormChange(null, form.getFieldsValue(true));
  };
  const industryOptions = useMemo(
    () => strategyIndustryOptions(industries, industryExcludeValue, industryIncludeValue),
    [industries, industryExcludeValue, industryIncludeValue]
  );
  const weightTotal = useMemo(
    () => factorsValue.reduce((total, item) => total + (Number(item?.weight) || 0), 0),
    [factorsValue]
  );

  const loadStrategies = async () => {
    setListLoading(true);
    try {
      const rows = await api.get("/api/strategies");
      setStrategies(rows);
      return rows;
    } finally {
      setListLoading(false);
    }
  };

  const refreshStrategies = async () => {
    try {
      await loadStrategies();
    } catch (error) {
      message.error(`刷新策略列表失败：${errorText(error)}`);
    }
  };

  useEffect(() => {
    Promise.all([loadStrategies(), api.get("/api/factors")])
      .then(([, factorRows]) => {
        setFactors(factorRows);
      })
      .catch((error) => message.error(`初始化失败：${errorText(error)}`));
    api.get("/api/industries")
      .then(setIndustries)
      .catch((error) => message.warning(`行业列表加载失败：${errorText(error)}`));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const applyConfig = (config) => {
    form.setFieldsValue(formValuesFromConfig(config));
    setJsonText(JSON.stringify(config, null, 2));
    setJsonError(null);
  };

  const selectStrategy = async (strategyId) => {
    try {
      const data = await api.get(`/api/strategies/${strategyId}`);
      setCurrentId(strategyId);
      setDetail(data);
      setStatus(data.status);
      setSaveErrors(null);
      applyConfig(data.config);
      setEditorOpen(true);
    } catch (error) {
      message.error(`加载策略失败：${errorText(error)}`);
    }
  };

  const handleFormChange = (_changed, allValues) => {
    try {
      let base = {};
      try {
        base = JSON.parse(jsonText);
      } catch {
        base = detail?.config || {};
      }
      const config = configFromForm(allValues, base);
      setJsonText(JSON.stringify(config, null, 2));
    } catch {
      /* 表单中间态可能缺少日期，保持上一次 JSON */
    }
  };

  const handleJsonChange = (event) => {
    const text = event.target.value;
    setJsonText(text);
    if (!text.trim()) {
      setJsonError("JSON 不能为空");
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (error) {
      setJsonError(`JSON 解析失败：${error.message}`);
      return;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      setJsonError("JSON 顶层必须是对象");
      return;
    }
    setJsonError(null);
    form.setFieldsValue(formValuesFromConfig(parsed));
  };

  const createNew = () => {
    const config = defaultConfig();
    if (factors.length > 0) {
      const picked = factors.slice(0, Math.min(3, factors.length));
      const weight = Number((1 / picked.length).toFixed(6));
      config.factors = picked.map((factor, index) => ({
        name: factor.name,
        weight: index === picked.length - 1 ? Number((1 - weight * (picked.length - 1)).toFixed(6)) : weight,
        pre: [],
      }));
    }
    setCurrentId(null);
    setDetail(null);
    setStatus("draft");
    setSaveErrors(null);
    applyConfig(config);
    setEditorOpen(true);
  };

  const closeEditor = () => {
    setEditorOpen(false);
    setCurrentId(null);
    setDetail(null);
    setStatus("draft");
    setSaveErrors(null);
    form.resetFields();
    applyConfig(defaultConfig());
  };

  const buildPayload = () => {
    let base;
    try {
      base = JSON.parse(jsonText);
    } catch (error) {
      setSaveErrors([`JSON 解析失败：${error.message}`]);
      return null;
    }
    // 以表单值为准再归一化一次，确保多选默认值/推导字段与 JSON 一致
    return configFromForm(form.getFieldsValue(true), base);
  };

  const handleSave = async () => {
    const exitErrors = exitRuleValidationErrors(form.getFieldsValue(true).exitRules);
    if (exitErrors.length > 0) {
      setSaveErrors(exitErrors);
      message.error(exitErrors[0]);
      return;
    }
    const payload = buildPayload();
    if (!payload) {
      return;
    }
    setSaving(true);
    setSaveErrors(null);
    try {
      if (currentId) {
        const saved = await api.post(
          `/api/strategies/${currentId}/save`,
          payload,
          { status }
        );
        message.success(`已保存 ${saved.name} v${saved.version}`);
      } else {
        const saved = await api.post("/api/strategies", payload, { status });
        message.success(`已创建 ${saved.name} v${saved.version}`);
      }
      closeEditor();
      await refreshStrategies();
    } catch (error) {
      if (error instanceof Error && Array.isArray(error.payload?.detail)) {
        setSaveErrors(error.payload.detail);
      } else {
        setSaveErrors([errorText(error)]);
      }
      message.error(`保存失败：${errorText(error)}`);
    } finally {
      setSaving(false);
    }
  };

  const openClone = (row) => {
    const strategyId = row?.strategy_id ?? currentId;
    if (!strategyId) {
      return;
    }
    setCloneId(strategyId);
    setCloneName(`${row?.name ?? detail?.name ?? "策略"}-副本`);
    setCloneOpen(true);
  };

  const handleClone = async () => {
    if (!cloneId || !cloneName.trim()) {
      return;
    }
    setCloning(true);
    try {
      const cloned = await api.post(`/api/strategies/${cloneId}/clone`, {
        name: cloneName.trim(),
        status: "draft",
      });
      message.success(`已克隆为 ${cloned.name} v${cloned.version}`);
      setCloneOpen(false);
      setCloneId(null);
      setCloneName("");
      await refreshStrategies();
      await selectStrategy(cloned.strategy_id);
    } catch (error) {
      message.error(`克隆失败：${errorText(error)}`);
    } finally {
      setCloning(false);
    }
  };

  const handleRowStatus = async (row) => {
    const nextStatus = row.status === "active" ? "retired" : "active";
    const request = strategyStatusRequest(row.strategy_id, nextStatus);
    setRowActionId(row.strategy_id);
    try {
      const updated = await api.patch(request.path, request.body);
      if (currentId === row.strategy_id) {
        setDetail(updated);
        setStatus(updated.status);
      }
      await loadStrategies();
      message.success(
        `${updated.name} v${updated.version}已${nextStatus === "active" ? "激活" : "停用"}`
      );
    } catch (error) {
      message.error(`状态更新失败：${errorText(error)}`);
    } finally {
      setRowActionId(null);
    }
  };

  const handleDelete = async (row) => {
    setRowActionId(row.strategy_id);
    try {
      await api.del(strategyDeleteUrl(row.strategy_id));
      message.success(`已删除 ${row.name} v${row.version}`);
      if (currentId === row.strategy_id) {
        closeEditor();
      }
      await refreshStrategies();
    } catch (error) {
      message.error(`删除失败：${errorText(error)}`);
    } finally {
      setRowActionId(null);
    }
  };

  const latestStrategies = useMemo(() => latestStrategyRows(strategies), [strategies]);
  const filteredStrategies = useMemo(
    () => latestStrategies.filter((row) => {
      if (statusFilter !== "all") {
        if (statusFilter === "inactive" ? row.status === "active" : row.status !== statusFilter) {
          return false;
        }
      }
      if (originFilter !== "all" && row.origin !== originFilter) {
        return false;
      }
      if (aiFactorFilter !== "all" && Boolean(row.has_ai_factor) !== (aiFactorFilter === "yes")) {
        return false;
      }
      return true;
    }),
    [statusFilter, originFilter, aiFactorFilter, latestStrategies]
  );
  const historyRows = useMemo(
    () =>
      strategies
        .filter((row) => row.name === historyName)
        .sort((left, right) => Number(right.version) - Number(left.version)),
    [historyName, strategies]
  );

  const factorOptions = strategyFactorOptions(factors);
  const editorStrategyOptions = useMemo(() => {
    const rows = [...latestStrategies];
    if (detail && !rows.some((row) => row.strategy_id === detail.strategy_id)) {
      rows.push(detail);
    }
    return rows.map((row) => ({
      value: row.strategy_id,
      label: `${row.name} v${row.version} · ${row.status}`,
    }));
  }, [detail, latestStrategies]);

  return (
    <div className="page-stack">
      <Card
        title="策略配置列表"
        extra={
          <Space wrap>
            <Select
              value={statusFilter}
              onChange={setStatusFilter}
              style={{ width: 120 }}
              options={[
                { value: "all", label: "全部状态" },
                { value: "active", label: "已激活" },
                { value: "inactive", label: "未激活" },
              ]}
            />
            <Select
              value={originFilter}
              onChange={setOriginFilter}
              style={{ width: 120 }}
              options={[
                { value: "all", label: "全部来源" },
                { value: "ai", label: "AI 生成" },
                { value: "manual", label: "人工" },
              ]}
            />
            <Select
              value={aiFactorFilter}
              onChange={setAiFactorFilter}
              style={{ width: 140 }}
              options={[
                { value: "all", label: "AI 因子不限" },
                { value: "yes", label: "含 AI 因子" },
                { value: "no", label: "不含 AI 因子" },
              ]}
            />
            <Button onClick={refreshStrategies} loading={listLoading}>刷新</Button>
            <Button type="primary" onClick={createNew}>新增策略配置</Button>
          </Space>
        }
      >
        <Table
          rowKey="strategy_id"
          loading={listLoading}
          dataSource={filteredStrategies}
          scroll={{ x: 1420 }}
          pagination={{ defaultPageSize: 10, showTotal: (total) => `共 ${total} 个策略` }}
          locale={{ emptyText: <Empty description="暂无符合条件的策略配置" /> }}
          columns={[
            { title: "策略名", dataIndex: "name", width: 180, fixed: "left" },
            {
              title: "来源",
              key: "origin_badge",
              width: 150,
              render: (_, row) => <OriginBadge item={row} />,
            },
            { title: "版本", dataIndex: "version", width: 80, render: (value) => `v${value}` },
            {
              title: "状态",
              dataIndex: "status",
              width: 160,
              render: (value) => (
                <Tag color={STATUS_COLORS[value] || "default"}>{strategyStatusLabel(value)}</Tag>
              ),
            },
            {
              title: "配置哈希",
              dataIndex: "config_hash",
              width: 150,
              render: (value) => value?.slice(0, 12) || "-",
            },
            {
              title: "更新时间",
              dataIndex: "created_at",
              width: 150,
              render: (value) => (value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "-"),
            },
            {
              title: "操作",
              key: "actions",
              width: 650,
              fixed: "right",
              render: (_, row) => (
                <Space size={0} wrap>
                  <Button type="link" size="small" onClick={() => selectStrategy(row.strategy_id)}>
                    编辑/查看
                  </Button>
                  <Button
                    type="link"
                    size="small"
                    onClick={() => {
                      setHistoryName(row.name);
                      setHistoryOpen(true);
                    }}
                  >
                    历史版本
                  </Button>
                  <Button type="link" size="small" onClick={() => openClone(row)}>克隆</Button>
                  <Button
                    type="link"
                    size="small"
                    onClick={() => navigate(`/backtest?strategy=${row.strategy_id}`)}
                  >
                    回测
                  </Button>
                  <LineageModal strategyId={row.strategy_id} />
                  <Popconfirm
                    title={row.status === "active" ? "确认停用该策略版本？" : "确认激活该策略版本？"}
                    description={row.status === "active" ? "停用不会删除历史数据。" : "激活前将执行策略可满足性检查。"}
                    onConfirm={() => handleRowStatus(row)}
                    okButtonProps={{ loading: rowActionId === row.strategy_id }}
                  >
                    <Button type="link" size="small">
                      {row.status === "active" ? "停用" : "激活"}
                    </Button>
                  </Popconfirm>
                  <Popconfirm
                    title="确认删除该策略版本？"
                    description="仅删除当前版本；存在任务或研究历史引用时将被拒绝。"
                    onConfirm={() => handleDelete(row)}
                    okButtonProps={{ danger: true, loading: rowActionId === row.strategy_id }}
                    okText="删除"
                  >
                    <Button type="link" size="small" danger>删除</Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title={historyName ? `历史版本 · ${historyName}` : "历史版本"}
        open={historyOpen}
        onCancel={() => setHistoryOpen(false)}
        footer={null}
        width={860}
      >
        <Table
          rowKey="strategy_id"
          size="small"
          dataSource={historyRows}
          pagination={false}
          locale={{ emptyText: <Empty description="该策略没有历史版本" /> }}
          columns={[
            {
              title: "版本",
              dataIndex: "version",
              width: 110,
              render: (value) => (
                <Space size={4}>
                  <span>v{value}</span>
                  {value === historyRows[0]?.version ? <Tag color="blue">最新</Tag> : null}
                </Space>
              ),
            },
            {
              title: "来源",
              key: "origin_badge",
              width: 150,
              render: (_, row) => <OriginBadge item={row} />,
            },
            {
              title: "状态",
              dataIndex: "status",
              width: 150,
              render: (value) => (
                <Tag color={STATUS_COLORS[value] || "default"}>{strategyStatusLabel(value)}</Tag>
              ),
            },
            {
              title: "配置哈希",
              dataIndex: "config_hash",
              width: 130,
              render: (value) => value?.slice(0, 12) || "-",
            },
            {
              title: "更新时间",
              dataIndex: "created_at",
              width: 150,
              render: (value) => (value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "-"),
            },
            {
              title: "操作",
              width: 80,
              render: (_, row) => (
                <Button
                  type="link"
                  size="small"
                  onClick={() => {
                    setHistoryOpen(false);
                    selectStrategy(row.strategy_id);
                  }}
                >
                  查看
                </Button>
              ),
            },
          ]}
        />
      </Modal>

      <WalkForwardPanel strategies={latestStrategies} />

      <Modal
        title={detail ? `策略配置 · ${detail.name} v${detail.version}` : "新增策略配置"}
        open={editorOpen}
        onCancel={closeEditor}
        footer={null}
        width={1400}
        maskClosable={!saving}
        closable={!saving}
        keyboard={!saving}
      >
        <div className="page-stack">
      <Card>
        <div className="toolbar">
          <Select
            style={{ minWidth: 320 }}
            placeholder="选择策略"
            value={currentId ?? undefined}
            onChange={selectStrategy}
            options={editorStrategyOptions}
            notFoundContent={<Empty description="尚无策略" />}
          />
          <Space wrap>
            <Button onClick={createNew}>新建</Button>
            <Button
              onClick={() => openClone()}
              disabled={!currentId}
            >
              克隆
            </Button>
            <Select value={status} onChange={setStatus} options={STATUS_OPTIONS} />
            <Button type="primary" onClick={handleSave} loading={saving}>
              {currentId ? "保存新版本" : "创建策略"}
            </Button>
            <Button
              disabled={!currentId}
              onClick={() => navigate(`/backtest?strategy=${currentId}`)}
            >
              去回测
            </Button>
            <LineageModal strategyId={currentId} />
          </Space>
          {detail ? (
            <Space wrap>
              <Tag color={STATUS_COLORS[detail.status] || "default"}>{detail.status}</Tag>
              <OriginBadge item={detail} />
              <Typography.Text type="secondary">
                v{detail.version} · {detail.config_hash?.slice(0, 12)}
              </Typography.Text>
            </Space>
          ) : (
            <Tag color="default">未保存</Tag>
          )}
        </div>
      </Card>

      {saveErrors?.length ? (
        <Alert
          type="error"
          showIcon
          message="策略校验未通过"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {saveErrors.map((item, index) => (
                <li key={`${item}-${index}`}>{item}</li>
              ))}
            </ul>
          }
        />
      ) : null}

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={14}>
          <Card title="配置表单">
            <Form
              form={form}
              layout="vertical"
              onValuesChange={handleFormChange}
              initialValues={formValuesFromConfig(defaultConfig())}
            >
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item
                    name="name"
                    label="策略名"
                    rules={[{ required: true, message: "请输入策略名" }]}
                    extra="已保存策略不可改名（保存时后端会拒绝）"
                  >
                    <Input maxLength={64} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name="universe"
                    label="股票池"
                    rules={[{ required: true, message: "请输入股票池" }]}
                  >
                    <Input />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">
                <Space size={6}>
                  <span>因子权重与预处理</span>
                  <Tooltip title={PREPROCESS_HELP} placement="topLeft">
                    <QuestionCircleOutlined aria-label="预处理流水线说明" style={{ color: "#1677ff", cursor: "help" }} />
                  </Tooltip>
                </Space>
              </Divider>
              <Form.List name="factors">
                {(fields, { add, remove }) => (
                  <div className="page-stack">
                    {fields.map((field) => (
                      <Row key={field.key} gutter={8} align="middle" style={{ width: "100%" }}>
                        <Col flex="1 1 200px">
                          <Form.Item
                            name={[field.name, "name"]}
                            rules={[{ required: true, message: "选择因子" }]}
                            style={{ marginBottom: 8 }}
                          >
                            <Select
                              showSearch
                              placeholder="选择因子（中英文搜索）"
                              options={factorOptions}
                              filterOption={strategyFactorFilterOption}
                            />
                          </Form.Item>
                        </Col>
                        <Col flex="0 0 120px">
                          <Form.Item
                            name={[field.name, "weight"]}
                            rules={[{ required: true, message: "权重" }]}
                            style={{ marginBottom: 8 }}
                          >
                            <InputNumber
                              min={0.0001}
                              max={1}
                              step={0.05}
                              style={{ width: "100%" }}
                            />
                          </Form.Item>
                        </Col>
                        <Col flex="1 1 200px">
                          <Form.Item name={[field.name, "pre"]} style={{ marginBottom: 8 }}>
                            <Select
                              mode="multiple"
                              allowClear
                              placeholder="预处理流水线"
                              options={PREPROCESS_OPTIONS}
                            />
                          </Form.Item>
                        </Col>
                        <Col flex="0 0 40px">
                          <Button danger type="text" onClick={() => remove(field.name)}>
                            删
                          </Button>
                        </Col>
                      </Row>
                    ))}
                    <Space wrap>
                      <Button onClick={() => add({ name: undefined, weight: 0.1, pre: [] })}>
                        + 因子
                      </Button>
                      <Tag color={Math.abs(weightTotal - 1) <= 1e-6 ? "success" : "error"}>
                        权重合计 {weightTotal.toFixed(6)}
                      </Tag>
                    </Space>
                  </div>
                )}
              </Form.List>

              <Divider orientation="left">股票池过滤</Divider>
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item name={["filters", "board"]} label="板块（空 = 不限）">
                    <Select mode="multiple" allowClear options={BOARD_OPTIONS} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "mktcap"]}
                    label="流通市值区间（亿元）"
                  >
                    <MktcapRange />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["filters", "st"]}
                    label="允许 ST"
                    valuePropName="checked"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["filters", "suspend"]}
                    label="允许停牌"
                    valuePropName="checked"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["filters", "limit"]}
                    label="允许涨跌停"
                    valuePropName="checked"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item name={["filters", "roe_min"]} label="ROE 下限">
                    <InputNumber style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "industry_exclude"]}
                    label="排除行业"
                  >
                    <Select
                      mode="multiple"
                      showSearch
                      optionFilterProp="label"
                      options={industryOptions}
                      placeholder="请选择或搜索行业"
                    />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "industry_include"]}
                    label="仅限行业（空 = 不限）"
                  >
                    <Select
                      mode="multiple"
                      showSearch
                      optionFilterProp="label"
                      options={industryOptions}
                      placeholder="请选择或搜索行业"
                    />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "debt_ratio_max"]}
                    label="负债率上限"
                  >
                    <InputNumber style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">选股与组合</Divider>
              <Row gutter={16}>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "top_n"]} label="TopN">
                    <InputNumber min={1} max={500} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "max_weight"]} label="单票权重上限">
                    <InputNumber min={0.0001} max={1} step={0.05} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "turnover_cap"]} label="换手上限">
                    <InputNumber min={0} max={1} step={0.05} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "weighting"]} label="权重方式">
                    <Select options={WEIGHTING_OPTIONS} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "ic_lookback_days"]} label="IC 回看天数">
                    <InputNumber min={5} max={504} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">回测参数</Divider>
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item name={["backtest", "start"]} label="开始日">
                    <DatePicker style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item name={["backtest", "end"]} label="结束日">
                    <DatePicker style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item
                    name={["backtest", "benchmark"]}
                    label="基准"
                    rules={[{ required: true, message: "请输入基准代码" }]}
                  >
                    <Input placeholder="000300.SH" />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item
                    name={["backtest", "deal"]}
                    label="成交价"
                    extra="T+1 开盘更贴近实盘；当根 K 线用当日收盘成交，存在乐观偏差"
                  >
                    <Select options={DEAL_OPTIONS} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item
                    name={["backtest", "fee"]}
                    label="佣金乘子"
                    extra="基准佣金率、印花税与过户费按制度参数时间表逐日取值；1.0 为基准费率"
                  >
                    <InputNumber min={1} max={10} step={0.1} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "slippage"]} label="滑点">
                    <InputNumber min={0} max={0.1} step={0.0005} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "participation_cap"]} label="成交占比上限">
                    <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "initial_cash"]} label="初始资金">
                    <InputNumber min={1} step={10000} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">退出规则</Divider>
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["exitRules", "enabled"]}
                    label="启用持有型退出规则"
                    valuePropName="checked"
                    extra="启用后掉出 TopN 的持仓不卖出，只有止损/止盈/持有到期触发退出；关闭则沿用按调仓卖出的旧口径。"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
              </Row>
              <Row gutter={16}>
                <Col span={24}>
                  <ExitConditionRows
                    title="止损条件"
                    hint="点右侧 + 添加条件；行间的「与/或」决定组合，或开启新的一组，组内为与。"
                    basePath={["exitRules", "stop_loss_conditions"]}
                    conditions={exitStopConditions}
                    options={STOP_LOSS_MODE_OPTIONS}
                    disabled={!exitRulesEnabled}
                    addPlaceholder="添加止损条件"
                    selectPlaceholder="选择止损方式"
                    onChange={(next) => updateExitConditions("stop_loss_conditions", next)}
                    renderParams={renderStopParams}
                  />
                </Col>
                <Col span={24}>
                  <ExitConditionRows
                    title="止盈条件"
                    hint="与止损条件同时生效；启用后止损、止盈各至少保留一条。"
                    basePath={["exitRules", "take_profit_conditions"]}
                    conditions={exitTakeProfitConditions}
                    options={TAKE_PROFIT_MODE_OPTIONS}
                    disabled={!exitRulesEnabled}
                    addPlaceholder="添加止盈条件"
                    selectPlaceholder="选择止盈方式"
                    onChange={(next) => updateExitConditions("take_profit_conditions", next)}
                    renderParams={renderTakeProfitParams}
                  />
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item name={["exitRules", "max_holding_days"]} label="最长持有（交易日）">
                    <InputNumber
                      min={1}
                      max={504}
                      disabled={!exitRulesEnabled}
                      placeholder="不限"
                      style={{ width: "100%" }}
                    />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["exitRules", "cooldown_days"]}
                    label="冷却期（交易日）"
                    extra="退出后冷却期内不重新买入"
                  >
                    <InputNumber
                      min={0}
                      max={120}
                      disabled={!exitRulesEnabled}
                      style={{ width: "100%" }}
                    />
                  </Form.Item>
                </Col>
              </Row>
            </Form>
          </Card>
        </Col>

        <Col xs={24} xl={10}>
          <Card
            title="JSON 配置"
            extra={
              <Typography.Text type={jsonError ? "danger" : "secondary"}>
                {jsonError || "表单 ⇄ JSON 实时同步"}
              </Typography.Text>
            }
          >
            <Input.TextArea
              className="json-editor"
              value={jsonText}
              onChange={handleJsonChange}
              spellCheck={false}
              autoSize={{ minRows: 28, maxRows: 44 }}
            />
          </Card>
          {detail?.lineage ? (
            <Card title="血缘" style={{ marginTop: 16 }}>
              <pre className="json-preview">{JSON.stringify(detail.lineage, null, 2)}</pre>
            </Card>
          ) : null}
        </Col>
      </Row>
        </div>
      </Modal>

      <Modal
        title="克隆策略"
        open={cloneOpen}
        onCancel={() => {
          setCloneOpen(false);
          setCloneId(null);
        }}
        onOk={handleClone}
        confirmLoading={cloning}
        okText="克隆"
        okButtonProps={{ disabled: !cloneName.trim() }}
      >
        <Typography.Paragraph type="secondary">
          克隆会生成同一配置的新策略草稿，原策略保持不变。
        </Typography.Paragraph>
        <Input
          value={cloneName}
          onChange={(event) => setCloneName(event.target.value)}
          maxLength={64}
          placeholder="新策略名"
        />
      </Modal>
    </div>
  );
}
