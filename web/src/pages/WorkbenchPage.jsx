import { useCallback, useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Col,
  DatePicker,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Radio,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  TimePicker,
  Tooltip,
  Typography,
  message,
} from "antd";
import { PlayCircleOutlined, QuestionCircleOutlined, ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";
import StockSearch from "../components/StockSearch.jsx";
import { useStockDrawer } from "../components/stockDrawerContext.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";

const TEMPLATES = [
  { value: "daily_ingest", label: "日线数据拉取" },
  { value: "replay_ingest", label: "复盘数据准备" },
  { value: "strategy_backtest", label: "策略回测" },
  { value: "daily_pipeline", label: "日终主链路" },
  { value: "board_refresh", label: "板块归属刷新" },
  { value: "index_refresh", label: "大盘指数刷新" },
  { value: "social_ingest", label: "社区舆情采集" },
  { value: "social_watch", label: "博主发言监听" },
  { value: "walk_forward", label: "策略复验（walk-forward）" },
];

const DAILY_PIPELINE_HELP = (
  <div style={{ maxWidth: 440 }}>
    <div style={{ fontWeight: 600, marginBottom: 4 }}>收盘后的每日生产流水线</div>
    <div>依次完成数据更新、质量校验、复权、因子计算、信号生成、榜单发布，以及新闻、确认、命中跟踪、决策、LLM 分析和通知投递。</div>
    <div style={{ marginTop: 6 }}>用于生成当日选股与复盘结果，不是历史回测。各步骤都会记录状态，关键步骤失败会中止，其余步骤失败会降级并告警。</div>
  </div>
);

const REPLAY_CHANNELS = [
  { value: "limit_pool", label: "涨停池" },
  { value: "top_traders", label: "龙虎榜" },
  { value: "margin", label: "两融" },
];

const REBALANCE_OPTIONS = [
  { value: "daily", label: "每日调仓" },
  { value: "weekly", label: "每周调仓" },
  { value: "monthly", label: "每月调仓" },
];

const DEAL_OPTIONS = [
  { value: "T1_open", label: "T+1 开盘" },
  { value: "current_bar", label: "当根 K 线" },
];

const TASK_STATUS = {
  queued: ["default", "排队中"],
  running: ["processing", "运行中"],
  succeeded: ["success", "成功"],
  failed: ["error", "失败"],
  cancelling: ["warning", "取消中"],
  cancelled: ["default", "已取消"],
  abandoned: ["warning", "僵尸"],
};

const PERIODIC_SCHEDULES = ["daily", "weekly", "monthly"];
const DATE_RULE_OPTIONS = [
  { value: "trading_day", label: "交易日" },
  { value: "calendar_day", label: "自然日" },
  { value: "workday", label: "工作日（周一至周五）" },
  { value: "fixed", label: "固定日期" },
];
const WEEKDAY_OPTIONS = [
  { value: 1, label: "周一" },
  { value: 2, label: "周二" },
  { value: 3, label: "周三" },
  { value: 4, label: "周四" },
  { value: 5, label: "周五" },
  { value: 6, label: "周六" },
  { value: 7, label: "周日" },
];
const MONTH_DAY_OPTIONS = [
  ...Array.from({ length: 31 }, (_, index) => ({
    value: index + 1,
    label: `每月 ${index + 1} 日`,
  })),
  { value: -1, label: "每月最后一日（月末）" },
];

function validTemplate(value) {
  return TEMPLATES.some((item) => item.value === value) ? value : "daily_ingest";
}

function isPeriodic(schedule) {
  return PERIODIC_SCHEDULES.includes(schedule);
}

export function defaultTradeDateOffset() {
  return 0;
}

export function defaultAutoRetryLimit(template) {
  return template === "daily_ingest" ? 3 : 0;
}

export function activeStrategyRows(rows) {
  return (Array.isArray(rows) ? rows : []).filter((row) => row?.status === "active");
}

export function formatTradeDateOffset(offset) {
  const value = Number(offset) || 0;
  return value === 0 ? "T" : `T${value > 0 ? "+" : ""}${value}`;
}

function formatTime(value) {
  return value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "-";
}

function scheduleTimeText(definition) {
  return String(definition.schedule_time || definition.daily_time || "").slice(0, 5);
}

function taskStatusTag(status) {
  if (!status) return <Typography.Text type="secondary">尚未执行</Typography.Text>;
  const [color, label] = TASK_STATUS[status] || ["default", status];
  return <Tag color={color}>{label}</Tag>;
}

export function scheduleText(definition) {
  const time = scheduleTimeText(definition);
  if (definition.schedule_type === "daily") return `每日 ${time}`;
  if (definition.schedule_type === "weekly") {
    const selected = new Set(definition.weekdays || []);
    const weekdays = WEEKDAY_OPTIONS.filter((item) => selected.has(item.value))
      .map((item) => item.label)
      .join("、");
    return `每周 ${weekdays || "未选择星期"} ${time}`;
  }
  if (definition.schedule_type === "monthly") {
    const day = definition.month_day === -1 ? "月末最后一日" : `${definition.month_day || 1} 日`;
    return `每月 ${day} ${time}`;
  }
  if (definition.schedule_type === "once") return `单次 · ${formatTime(definition.run_at)}`;
  return "立即配置";
}

export function dateRuleText(definition) {
  const rule = definition.date_rule || "trading_day";
  if (rule === "fixed") return `固定日期 ${definition.fixed_date || "未设置"}（不应用偏移）`;
  const label = DATE_RULE_OPTIONS.find((item) => item.value === rule)?.label || rule;
  return `${label} ${formatTradeDateOffset(definition.date_offset)}`;
}

function dateRuleHint(rule) {
  if (rule === "calendar_day") return "目标日 = T + 偏移自然日；闭市日不调整。";
  if (rule === "workday") return "T 遇周末先归一到此前周五，再按周一至周五偏移；不额外识别法定节假日。";
  if (rule === "fixed") return "每次均使用固定日期，通用日期偏移不参与计算。";
  return "T 为计划执行日；先取 T 当日或之前最近开市日，再按开市日偏移。";
}

export function buildManualRunBody(targetDate) {
  const value = typeof targetDate === "string" ? targetDate : targetDate?.format("YYYY-MM-DD");
  return value ? { target_date: value } : {};
}

export function buildDependencyOptions(definitions, editingId) {
  return definitions
    .filter((definition) => definition.definition_id !== editingId)
    .map((definition) => ({
      value: definition.definition_id,
      label: `#${definition.definition_id} ${definition.name} · ${TEMPLATES.find((item) => item.value === definition.kind)?.label || definition.kind}${definition.enabled ? "" : " · 已停用"}`,
    }));
}

export function definitionDependencyIds(definition) {
  return [...(definition.depends_on_definition_ids || [])];
}

export function definitionBackfillDays(definition) {
  return definition.params?.backfill_days ?? 30;
}

export function defaultFundFlowBackfillDays() {
  return 0;
}

export function definitionFundFlowBackfillDays(definition) {
  return definition.params?.fund_flow_backfill_days ?? defaultFundFlowBackfillDays();
}

export function buildDailyPipelineParams({ periodic, mode, force, tradeDate, fundFlowBackfillDays }) {
  const params = {
    mode: periodic ? "scheduled" : mode,
    force,
    fund_flow_backfill_days: fundFlowBackfillDays,
  };
  if (!periodic) params.trade_date = tradeDate.format("YYYY-MM-DD");
  return params;
}

export function buildDefinitionBody({
  name,
  template,
  params,
  schedule,
  runAt,
  scheduleTime,
  dateOffset,
  dateRule,
  fixedDate,
  weekdays,
  monthDay,
  autoRetryLimit,
  autoRetryIntervalSeconds,
  dependsOnDefinitionIds,
}) {
  const periodic = isPeriodic(schedule);
  return {
    name,
    template,
    params,
    schedule_type: schedule,
    run_at: schedule === "once" && runAt ? runAt.toDate().toISOString() : null,
    schedule_time: periodic && scheduleTime ? scheduleTime.format("HH:mm:ss") : null,
    date_offset: periodic ? Number(dateOffset) || 0 : 0,
    date_rule: periodic ? dateRule : "trading_day",
    fixed_date: periodic && dateRule === "fixed" && fixedDate ? fixedDate.format("YYYY-MM-DD") : null,
    weekdays: schedule === "weekly" ? weekdays : null,
    month_day: schedule === "monthly" ? monthDay : null,
    auto_retry_limit: autoRetryLimit,
    auto_retry_interval_seconds: autoRetryIntervalSeconds,
    depends_on_definition_ids: dependsOnDefinitionIds ?? [],
  };
}

export async function saveTaskDefinition(client, editingId, body) {
  if (!editingId) return client.post("/api/task-definitions", body);
  const { template: _template, ...updates } = body;
  return client.patch(`/api/task-definitions/${editingId}`, updates);
}

export async function saveBacktestDefinitions(client, body) {
  return client.post("/api/task-definitions/backtest", body);
}

export async function deleteTaskDefinition(client, definitionId) {
  return client.del(`/api/task-definitions/${definitionId}`);
}

export default function WorkbenchPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { tradeDate: latestTradeDate, error: calendarError } = useLatestTradeDate(undefined, { dataOnly: true });
  const [template, setTemplate] = useState(() => validTemplate(searchParams.get("template")));
  const [name, setName] = useState("");
  const [ingestRange, setIngestRange] = useState([dayjs("2007-01-01"), null]);
  const [replayRange, setReplayRange] = useState([null, null]);
  const [backtestRange, setBacktestRange] = useState();
  const [stockScope, setStockScope] = useState("symbols");
  const [stocks, setStocks] = useState([]);
  const drawer = useStockDrawer();
  const [channels, setChannels] = useState(REPLAY_CHANNELS.map((item) => item.value));
  const [tradeDate, setTradeDate] = useState(null);
  const [mode, setMode] = useState("manual");
  const [force, setForce] = useState(false);
  const [strategies, setStrategies] = useState([]);
  const [strategyMode, setStrategyMode] = useState("single");
  const [strategyId, setStrategyId] = useState(() => Number(searchParams.get("strategy")) || undefined);
  const [rebalance, setRebalance] = useState("monthly");
  const [deal, setDeal] = useState();
  const [fee, setFee] = useState();
  const [stamp, setStamp] = useState();
  const [slippage, setSlippage] = useState();
  const [participationCap, setParticipationCap] = useState();
  const [initialCash, setInitialCash] = useState();
  const [schedule, setSchedule] = useState("now");
  const [runAt, setRunAt] = useState(null);
  const [scheduleTime, setScheduleTime] = useState(dayjs("18:00", "HH:mm"));
  const [dateOffset, setDateOffset] = useState(0);
  const [dateRule, setDateRule] = useState("trading_day");
  const [fixedDate, setFixedDate] = useState(null);
  const [weekdays, setWeekdays] = useState([1]);
  const [monthDay, setMonthDay] = useState(1);
  const [backfillDays, setBackfillDays] = useState(30);
  const [fundFlowBackfillDays, setFundFlowBackfillDays] = useState(() => defaultFundFlowBackfillDays());
  const [workers, setWorkers] = useState(2);
  const [autoRetryLimit, setAutoRetryLimit] = useState(() => defaultAutoRetryLimit(validTemplate(searchParams.get("template"))));
  const [autoRetryIntervalSeconds, setAutoRetryIntervalSeconds] = useState(300);
  const [dependsOnDefinitionIds, setDependsOnDefinitionIds] = useState([]);
  const [wfStrategyId, setWfStrategyId] = useState(null);
  const [wfFolds, setWfFolds] = useState(4);
  const [wfTrainMonths, setWfTrainMonths] = useState(6);
  const [wfTestMonths, setWfTestMonths] = useState(3);
  const [wfRebalance, setWfRebalance] = useState("monthly");
  const [submitting, setSubmitting] = useState(false);
  const [definitions, setDefinitions] = useState([]);
  const [definitionsLoading, setDefinitionsLoading] = useState(false);
  const [definitionsError, setDefinitionsError] = useState(null);
  const [operatingId, setOperatingId] = useState(null);
  const [editingDefinition, setEditingDefinition] = useState(null);
  const [editorOpen, setEditorOpen] = useState(false);
  const [runDefinition, setRunDefinition] = useState(null);
  const [manualDate, setManualDate] = useState(null);
  const activeStrategies = activeStrategyRows(strategies);

  const loadDefinitions = useCallback(async () => {
    setDefinitionsLoading(true);
    try {
      const rows = await api.get("/api/task-definitions", { limit: 200 });
      setDefinitions(rows || []);
      setDefinitionsError(null);
    } catch (error) {
      setDefinitionsError(errorText(error));
    } finally {
      setDefinitionsLoading(false);
    }
  }, []);

  useEffect(() => {
    loadDefinitions();
  }, [loadDefinitions]);

  useEffect(() => {
    if (!latestTradeDate) return;
    setIngestRange((current) => [
      current?.[0] || dayjs("2007-01-01"),
      current?.[1] || latestTradeDate,
    ]);
    setReplayRange((current) => [
      current?.[0] || latestTradeDate.subtract(19, "day"),
      current?.[1] || latestTradeDate,
    ]);
    setTradeDate((current) => current || latestTradeDate);
  }, [latestTradeDate]);

  useEffect(() => {
    if (searchParams.has("template")) setEditorOpen(true);
  }, [searchParams]);

  useEffect(() => {
    if (editingDefinition) return;
    const requestedTemplate = validTemplate(searchParams.get("template"));
    setTemplate(requestedTemplate);
    setDateOffset(defaultTradeDateOffset(requestedTemplate));
    setAutoRetryLimit(defaultAutoRetryLimit(requestedTemplate));
    if (requestedTemplate === "strategy_backtest" && isPeriodic(schedule)) setSchedule("now");
    const requestedStrategy = Number(searchParams.get("strategy"));
    if (requestedStrategy > 0) {
      setStrategyMode("single");
      setStrategyId(requestedStrategy);
    }
  }, [searchParams, editingDefinition]);

  useEffect(() => {
    let cancelled = false;
    api
      .get("/api/strategies")
      .then((rows) => {
        if (cancelled) return;
        const list = rows || [];
        setStrategies(list);
        const active = activeStrategyRows(list);
        const requested = Number(searchParams.get("strategy"));
        const preferred =
          active.find((row) => row.strategy_id === requested) || active[0];
        if (preferred) {
          setStrategyId((current) =>
            active.some((row) => row.strategy_id === current)
              ? current
              : preferred.strategy_id
          );
        } else {
          setStrategyId(null);
        }
      })
      .catch((error) => message.error(`加载策略失败：${errorText(error)}`));
    return () => {
      cancelled = true;
    };
  }, [searchParams]);

  useEffect(() => {
    if (template !== "strategy_backtest" || strategyMode !== "single" || !strategyId) {
      return undefined;
    }
    let cancelled = false;
    api
      .get(`/api/strategies/${strategyId}`)
      .then((detail) => {
        if (cancelled) return;
        const backtest = detail.config?.backtest || {};
        setBacktestRange(
          backtest.start && backtest.end
            ? [dayjs(backtest.start), dayjs(backtest.end)]
            : undefined
        );
        setRebalance("monthly");
        setDeal(backtest.deal);
        setFee(backtest.fee);
        setStamp(backtest.stamp);
        setSlippage(backtest.slippage);
        setParticipationCap(backtest.participation_cap);
        setInitialCash(backtest.initial_cash);
      })
      .catch((error) => message.error(`加载策略详情失败：${errorText(error)}`));
    return () => {
      cancelled = true;
    };
  }, [strategyId, strategyMode, template]);

  const addStock = (stock) => {
    setStocks((current) =>
      current.some((item) => item.symbol === stock.symbol) ? current : [...current, stock]
    );
  };

  const changeTemplate = (value) => {
    setTemplate(value);
    setDateOffset(defaultTradeDateOffset(value));
    setDateRule("trading_day");
    setBackfillDays(30);
    setFundFlowBackfillDays(defaultFundFlowBackfillDays());
    setWorkers(2);
    setAutoRetryLimit(defaultAutoRetryLimit(value));
    setAutoRetryIntervalSeconds(300);
    if (value === "strategy_backtest" && isPeriodic(schedule)) setSchedule("now");
  };

  const resetForm = () => {
    const requestedTemplate = validTemplate(searchParams.get("template"));
    setEditingDefinition(null);
    setName("");
    setTemplate(requestedTemplate);
    setStockScope("symbols");
    setStocks([]);
    setChannels(REPLAY_CHANNELS.map((item) => item.value));
    setIngestRange([dayjs("2007-01-01"), latestTradeDate]);
    setReplayRange([latestTradeDate?.subtract(19, "day") || null, latestTradeDate]);
    setTradeDate(latestTradeDate);
    setMode("manual");
    setForce(false);
    setSchedule("now");
    setRunAt(null);
    setScheduleTime(dayjs("18:00", "HH:mm"));
    setDateOffset(0);
    setDateRule("trading_day");
    setFixedDate(null);
    setWeekdays([1]);
    setMonthDay(1);
    setBackfillDays(30);
    setFundFlowBackfillDays(defaultFundFlowBackfillDays());
    setWorkers(2);
    setAutoRetryLimit(defaultAutoRetryLimit(requestedTemplate));
    setAutoRetryIntervalSeconds(300);
    setDependsOnDefinitionIds([]);
    setWfStrategyId(null);
    setWfFolds(4);
    setWfTrainMonths(6);
    setWfTestMonths(3);
    setWfRebalance("monthly");
  };

  const openCreate = () => {
    resetForm();
    setEditorOpen(true);
  };

  const closeEditor = () => {
    setEditorOpen(false);
    resetForm();
  };

  const startEdit = (definition) => {
    if (definition.kind === "strategy_backtest") return;
    const params = definition.params || {};
    setEditingDefinition(definition);
    setName(definition.name);
    setTemplate(definition.kind);
    setSchedule(definition.schedule_type);
    setRunAt(definition.run_at ? dayjs(definition.run_at) : null);
    setScheduleTime(definition.schedule_time ? dayjs(definition.schedule_time, "HH:mm:ss") : dayjs("18:00", "HH:mm"));
    setDateOffset(definition.date_offset ?? 0);
    setDateRule(definition.date_rule || "trading_day");
    setFixedDate(definition.fixed_date ? dayjs(definition.fixed_date) : null);
    setWeekdays(definition.weekdays?.length ? definition.weekdays : [1]);
    setMonthDay(definition.month_day ?? 1);
    setBackfillDays(definitionBackfillDays(definition));
    setFundFlowBackfillDays(definitionFundFlowBackfillDays(definition));
    setWorkers(params.workers ?? 2);
    setAutoRetryLimit(definition.auto_retry_limit ?? defaultAutoRetryLimit(definition.kind));
    setAutoRetryIntervalSeconds(definition.auto_retry_interval_seconds ?? 300);
    setDependsOnDefinitionIds(definitionDependencyIds(definition));
    setStockScope(params.all_market ? "all" : "symbols");
    setStocks((params.symbols || []).map((symbol) => ({ symbol, name: symbol })));
    setChannels(params.channels || REPLAY_CHANNELS.map((item) => item.value));
    setIngestRange(
      params.start && params.end
        ? [dayjs(params.start), dayjs(params.end)]
        : [dayjs("2007-01-01"), latestTradeDate]
    );
    setReplayRange(
      params.start && params.end
        ? [dayjs(params.start), dayjs(params.end)]
        : [latestTradeDate?.subtract(19, "day") || null, latestTradeDate]
    );
    setTradeDate(params.trade_date ? dayjs(params.trade_date) : latestTradeDate);
    setWfStrategyId(params.strategy_id ?? null);
    setWfFolds(params.folds ?? 4);
    setWfTrainMonths(params.train_months ?? 6);
    setWfTestMonths(params.test_months ?? 3);
    setWfRebalance(params.rebalance || "monthly");
    setMode(params.mode || "manual");
    setForce(Boolean(params.force));
    setEditorOpen(true);
  };

  const selectedTemplate = TEMPLATES.find((item) => item.value === template);
  const dependencyOptions = buildDependencyOptions(definitions, editingDefinition?.definition_id);

  const submit = async () => {
    const cleanName = name.trim();
    const periodic = isPeriodic(schedule);
    if (!cleanName) {
      message.warning("请填写任务名称");
      return;
    }
    if (!periodic && ["daily_ingest", "replay_ingest"].includes(template)) {
      const range = template === "daily_ingest" ? ingestRange : replayRange;
      if (!range?.[0] || !range?.[1]) {
        message.warning("请选择完整日期区间");
        return;
      }
    }
    if (!periodic && template === "daily_pipeline" && !tradeDate) {
      message.warning("请选择交易日");
      return;
    }
    if (["daily_ingest", "strategy_backtest"].includes(template) && stockScope === "symbols" && stocks.length === 0) {
      message.warning("请通过股票搜索添加至少一只股票，或选择全市场");
      return;
    }
    if (template === "replay_ingest" && channels.length === 0) {
      message.warning("请至少选择一个复盘渠道");
      return;
    }
    if (template === "strategy_backtest" && strategyMode === "single" && !strategyId) {
      message.warning("请选择策略");
      return;
    }
    if (schedule === "once") {
      if (!runAt) {
        message.warning("请选择计划执行时间");
        return;
      }
      if (!runAt.isAfter(dayjs())) {
        message.warning("计划执行时间必须晚于当前时间");
        return;
      }
    }
    if (periodic && !scheduleTime) {
      message.warning("请选择周期执行时刻");
      return;
    }
    if (schedule === "weekly" && weekdays.length === 0) {
      message.warning("请至少选择一个执行星期");
      return;
    }
    if (periodic && dateRule === "fixed" && !fixedDate) {
      message.warning("请选择固定目标日期");
      return;
    }

    const needsConfirmation =
      (template === "daily_ingest" && stockScope === "all") ||
      (template === "strategy_backtest" && (stockScope === "all" || strategyMode === "all"));

    const createDefinition = async () => {
      try {
        if (template === "strategy_backtest") {
          const body = {
            name: cleanName,
            schedule_type: schedule,
            run_at: schedule === "once" ? runAt.toDate().toISOString() : null,
            depends_on_definition_ids: dependsOnDefinitionIds,
            ...(strategyMode === "all" ? { all_strategies: true } : { strategy_id: strategyId }),
            symbols: stockScope === "symbols" ? stocks.map((item) => item.symbol) : [],
            all_market: stockScope === "all",
            confirm: needsConfirmation,
            rebalance,
            deal,
            fee,
            stamp,
            slippage,
            participation_cap: participationCap,
            initial_cash: initialCash,
          };
          if (backtestRange?.[0]) body.start = backtestRange[0].format("YYYY-MM-DD");
          if (backtestRange?.[1]) body.end = backtestRange[1].format("YYYY-MM-DD");
          const payload = await saveBacktestDefinitions(api, body);
          message.success(`已保存 ${payload.created ?? payload.definitions?.length ?? 0} 个回测配置，生成 ${payload.tasks?.length ?? 0} 条执行记录`);
        } else {
          let params;
          if (template === "daily_ingest") {
            params = {
              symbols: stockScope === "symbols" ? stocks.map((item) => item.symbol) : [],
              all_market: stockScope === "all",
              confirm: stockScope === "all",
              backfill_days: backfillDays,
              workers,
            };
            if (!periodic) {
              params.start = ingestRange[0].format("YYYY-MM-DD");
              params.end = ingestRange[1].format("YYYY-MM-DD");
            }
          } else if (template === "walk_forward") {
            params = {
              all_active: !wfStrategyId,
              ...(wfStrategyId ? { strategy_id: wfStrategyId } : {}),
              folds: wfFolds,
              train_months: wfTrainMonths,
              test_months: wfTestMonths,
              rebalance: wfRebalance,
            };
          } else if (template === "replay_ingest") {
            params = { channels, backfill_days: backfillDays };
            if (!periodic) {
              params.start = replayRange[0].format("YYYY-MM-DD");
              params.end = replayRange[1].format("YYYY-MM-DD");
            }
          } else {
            params = buildDailyPipelineParams({ periodic, mode, force, tradeDate, fundFlowBackfillDays });
          }
          const body = buildDefinitionBody({
            name: cleanName,
            template,
            params,
            schedule,
            runAt,
            scheduleTime,
            dateOffset,
            dateRule,
            fixedDate,
            weekdays,
            monthDay,
            autoRetryLimit,
            autoRetryIntervalSeconds,
            dependsOnDefinitionIds,
          });
          const payload = await saveTaskDefinition(api, editingDefinition?.definition_id, body);
          if (editingDefinition) {
            message.success(`配置“${payload.name}”已更新，仅影响未来执行${schedule === "now" ? "；保存立即配置不会自动执行" : ""}`);
          } else {
            message.success(`配置“${payload.definition.name}”已保存${payload.tasks?.length ? `，执行记录 #${payload.tasks[0].task_id} 已生成` : ""}`);
          }
        }
        closeEditor();
        await loadDefinitions();
      } catch (error) {
        message.error(`保存任务配置失败：${errorText(error)}`);
      } finally {
        setSubmitting(false);
      }
    };

    setSubmitting(true);
    if (needsConfirmation) {
      const scopes = [
        template === "strategy_backtest" && strategyMode === "all" ? "全部策略" : null,
        stockScope === "all" && ["daily_ingest", "strategy_backtest"].includes(template) ? "全市场股票" : null,
      ].filter(Boolean);
      Modal.confirm({
        title: `确认按${scopes.join("、")}保存配置？`,
        content: "该操作可能创建大量工作项并持续访问外部数据源，请确认执行范围与日期规则或日期区间无误。",
        okText: "确认保存",
        okButtonProps: { danger: true },
        cancelText: "返回检查",
        onOk: createDefinition,
        onCancel: () => setSubmitting(false),
      });
    } else {
      await createDefinition();
    }
  };

  const operateDefinition = async (definition, enabled) => {
    setOperatingId(definition.definition_id);
    try {
      await api.patch(`/api/task-definitions/${definition.definition_id}`, { enabled });
      message.success(enabled ? "周期配置已启用" : "周期配置已停用");
      await loadDefinitions();
    } catch (error) {
      message.error(`操作失败：${errorText(error)}`);
    } finally {
      setOperatingId(null);
    }
  };

  const removeDefinition = async (definition) => {
    setOperatingId(definition.definition_id);
    try {
      await deleteTaskDefinition(api, definition.definition_id);
      if (editingDefinition?.definition_id === definition.definition_id) {
        closeEditor();
      }
      message.success(`任务配置“${definition.name}”已删除，历史执行记录仍保留`);
      await loadDefinitions();
    } catch (error) {
      message.error(`删除失败：${errorText(error)}`);
    } finally {
      setOperatingId(null);
    }
  };

  const openManualRun = (definition) => {
    setManualDate(null);
    setRunDefinition(definition);
  };

  const runManually = async () => {
    if (!runDefinition) return;
    setOperatingId(runDefinition.definition_id);
    try {
      const task = await api.post(
        `/api/task-definitions/${runDefinition.definition_id}/run`,
        buildManualRunBody(manualDate)
      );
      message.success(`已生成手工执行记录 #${task.task_id}，正常计划时间不变`);
      setRunDefinition(null);
      setManualDate(null);
      await loadDefinitions();
    } catch (error) {
      message.error(`手工执行失败：${errorText(error)}`);
    } finally {
      setOperatingId(null);
    }
  };

  const definitionColumns = [
    {
      title: "配置名称",
      dataIndex: "name",
      width: 240,
      render: (value, definition) => {
        const dependencies = definitionDependencyIds(definition).map((definitionId) => (
          definitions.find((item) => item.definition_id === definitionId)?.name || `#${definitionId}`
        ));
        return (
          <Space direction="vertical" size={0}>
            <Typography.Text strong>{value}</Typography.Text>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              #{definition.definition_id} · {TEMPLATES.find((item) => item.value === definition.kind)?.label || definition.kind}
            </Typography.Text>
            {dependencies.length > 0 ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                前置：{dependencies.join("、")} · 全部覆盖本次目标日期/区间且成功后才执行
              </Typography.Text>
            ) : null}
          </Space>
        );
      },
    },
    { title: "执行规则", key: "schedule", width: 205, render: (_, definition) => scheduleText(definition) },
    {
      title: "目标日期 / 回补",
      key: "date_rule",
      width: 245,
      render: (_, definition) => {
        const params = definition.params || {};
        let configuredDate = "-";
        if (isPeriodic(definition.schedule_type)) configuredDate = dateRuleText(definition);
        else if (["daily_ingest", "replay_ingest"].includes(definition.kind)) configuredDate = `${params.start || "-"} ～ ${params.end || "-"}`;
        else if (definition.kind === "daily_pipeline") configuredDate = `目标日 ${params.trade_date || "-"}`;
        else if (params.start || params.end) configuredDate = `回测 ${params.start || "策略默认"} ～ ${params.end || "策略默认"}`;
        return (
          <Space direction="vertical" size={2}>
            <Typography.Text>{configuredDate}</Typography.Text>
            {definition.kind === "daily_ingest" || (definition.kind === "replay_ingest" && isPeriodic(definition.schedule_type)) ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {isPeriodic(definition.schedule_type)
                  ? `回补 ${params.backfill_days ?? 30} 个自然日${Number(params.backfill_days ?? 30) === 0 ? "，只检查目标日" : ""}${definition.kind === "daily_ingest" ? " · " : ""}`
                  : ""}
                {definition.kind === "daily_ingest" ? `并行 ${params.workers ?? 2} 路` : ""}
              </Typography.Text>
            ) : null}
            {definition.kind === "daily_pipeline" ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                资金流回补 {definitionFundFlowBackfillDays(definition)} 个自然日{definitionFundFlowBackfillDays(definition) === 0 ? "，仅当日" : ""}
              </Typography.Text>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "自动重试",
      key: "retry",
      width: 185,
      render: (_, definition) => {
        if (!["daily_ingest", "replay_ingest"].includes(definition.kind)) {
          return <Typography.Text type="secondary">该模板不支持</Typography.Text>;
        }
        const limit = definition.auto_retry_limit ?? 0;
        return limit > 0
          ? `失败重试 ${limit} 次 · 间隔 ${definition.auto_retry_interval_seconds ?? 300} 秒`
          : "不自动重试";
      },
    },
    {
      title: "状态",
      key: "enabled",
      width: 100,
      render: (_, definition) => isPeriodic(definition.schedule_type)
        ? <Tag color={definition.enabled ? "green" : "default"}>{definition.enabled ? "已启用" : "已停用"}</Tag>
        : <Tag>{definition.schedule_type === "now" ? "立即配置" : "单次配置"}</Tag>,
    },
    { title: "下次计划", dataIndex: "next_run_at", width: 155, render: formatTime },
    {
      title: "最近执行",
      key: "latest",
      width: 175,
      render: (_, definition) => definition.latest_task_id ? (
        <Space size={6}>
          <Typography.Link onClick={() => navigate(`/tasks?task=${definition.latest_task_id}`)}>
            #{definition.latest_task_id}
          </Typography.Link>
          {taskStatusTag(definition.latest_task_status)}
        </Space>
      ) : taskStatusTag(null),
    },
    {
      title: "最近错误",
      dataIndex: "last_error",
      ellipsis: true,
      render: (value) => <Typography.Text type={value ? "danger" : "secondary"}>{value || "-"}</Typography.Text>,
    },
    {
      title: "操作",
      key: "actions",
      fixed: "right",
      width: 345,
      render: (_, definition) => (
        <Space size={8}>
          <Button
            size="small"
            icon={<PlayCircleOutlined />}
            loading={operatingId === definition.definition_id && runDefinition?.definition_id === definition.definition_id}
            onClick={() => openManualRun(definition)}
          >
            立即执行
          </Button>
          {definition.kind === "strategy_backtest" ? (
            <Tooltip title="模板/批量回测配置含固定策略参数，请新建配置，不支持在此编辑">
              <Button size="small" disabled>编辑</Button>
            </Tooltip>
          ) : (
            <Button size="small" onClick={() => startEdit(definition)}>编辑</Button>
          )}
          <Popconfirm
            title={`删除任务配置“${definition.name}”？`}
            description="历史执行记录会保留；仍有排队或运行中任务时需先取消。"
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true }}
            onConfirm={() => removeDefinition(definition)}
          >
            <Button size="small" danger>删除</Button>
          </Popconfirm>
          {isPeriodic(definition.schedule_type) ? (
            <Switch
              size="small"
              checked={definition.enabled}
              loading={operatingId === definition.definition_id && !runDefinition}
              checkedChildren="启用"
              unCheckedChildren="停用"
              onChange={(checked) => operateDefinition(definition, checked)}
            />
          ) : null}
        </Space>
      ),
    },
  ];

  const stockFields = (
    <>
      <Col xs={24} md={12}>
        <Form.Item label="股票范围" required>
          <Radio.Group
            value={stockScope}
            onChange={(event) => setStockScope(event.target.value)}
            options={[
              { value: "symbols", label: "指定股票" },
              { value: "all", label: "全市场（需二次确认）" },
            ]}
          />
        </Form.Item>
      </Col>
      {stockScope === "symbols" ? (
        <Col xs={24}>
          <Form.Item label="添加股票" required>
            <StockSearch onSelect={addStock} placeholder="搜索代码 / 中文名 / 别名后选择" width="100%" />
            <div className="tag-list selected-stock-list">
              {stocks.map((stock) => (
                <Tag
                  key={stock.symbol}
                  closable
                  style={{ cursor: "pointer" }}
                  onClick={() => drawer?.openStockDrawer?.({ symbol: stock.symbol, name: stock.name })}
                  onClose={(event) => {
                    event.preventDefault();
                    event.stopPropagation();
                    setStocks((current) => current.filter((item) => item.symbol !== stock.symbol));
                  }}
                >
                  {stock.name} {stock.symbol}
                </Tag>
              ))}
              {stocks.length === 0 ? <Typography.Text type="secondary">尚未选择股票</Typography.Text> : null}
            </div>
          </Form.Item>
        </Col>
      ) : null}
    </>
  );

  return (
    <div className="page-stack">
      {calendarError ? <Alert type="error" showIcon message="无法确定最近交易日" description={`${calendarError}；日期仍可手动选择。`} /> : null}
      <Modal
        title={editingDefinition ? `编辑任务配置 #${editingDefinition.definition_id}` : "新建任务配置"}
        open={editorOpen}
        onCancel={closeEditor}
        footer={null}
        width={1100}
        destroyOnHidden
        maskClosable={!submitting}
        closable={!submitting}
      >
        <Alert
          type={editingDefinition ? "warning" : "info"}
          showIcon
          message={editingDefinition ? "编辑仅影响未来执行" : "配置与执行记录分离"}
          description={editingDefinition
            ? "保存使用 PATCH 更新配置，不修改已生成的执行记录，也不会补跑历史任务；立即配置在编辑保存时不会自动执行。"
            : "这里保存命名配置；任务中心只展示每次实际执行。周期任务默认交易日 T（偏移 0），日线默认回补 30 个自然日、失败重试 3 次且间隔 300 秒。"}
          style={{ marginBottom: 20 }}
        />
        <Form layout="vertical" onFinish={submit}>
          <Row gutter={[16, 0]}>
            <Col xs={24} md={12}>
              <Form.Item label="任务名称" required extra="用于在配置列表和执行记录中识别任务">
                <Input value={name} onChange={(event) => setName(event.target.value)} maxLength={160} showCount placeholder="例如：每日日线增量更新" />
              </Form.Item>
            </Col>
            <Col xs={24} md={12}>
              <Form.Item
                label={(
                  <Space size={6}>
                    <span>任务模板</span>
                    {template === "daily_pipeline" ? (
                      <Tooltip title={DAILY_PIPELINE_HELP} placement="topLeft">
                        <QuestionCircleOutlined aria-label="日终主链路说明" style={{ color: "#1677ff", cursor: "help" }} />
                      </Tooltip>
                    ) : null}
                  </Space>
                )}
                required
                extra={editingDefinition ? "编辑时不能更换任务模板" : undefined}
              >
                <Select value={template} onChange={changeTemplate} options={TEMPLATES} disabled={Boolean(editingDefinition)} />
              </Form.Item>
            </Col>

            {template === "daily_ingest" ? (
              <>
                {!isPeriodic(schedule) ? (
                  <Col xs={24} md={12}>
                    <Form.Item label="日期区间" required>
                      <DatePicker.RangePicker style={{ width: "100%" }} value={ingestRange} onChange={setIngestRange} allowClear={false} />
                    </Form.Item>
                  </Col>
                ) : null}
                <Col xs={24} md={12}>
                  <Form.Item
                    label="并行拉取数"
                    extra="按股票并行，默认 2 路；3～4 路可能触发数据源限流，失败增多时请调回 1～2。任务级仍保持单实例。"
                  >
                    <Select
                      aria-label="并行拉取数"
                      value={workers}
                      onChange={setWorkers}
                      options={[1, 2, 3, 4].map((value) => ({ value, label: `${value} 路` }))}
                    />
                  </Form.Item>
                </Col>
                {stockFields}
              </>
            ) : null}

            {template === "replay_ingest" ? (
              <>
                {!isPeriodic(schedule) ? (
                  <Col xs={24} md={12}>
                    <Form.Item label="日期区间" required>
                      <DatePicker.RangePicker style={{ width: "100%" }} value={replayRange} onChange={setReplayRange} allowClear={false} />
                    </Form.Item>
                  </Col>
                ) : null}
                <Col xs={24} md={12}>
                  <Form.Item label="复盘渠道" required>
                    <Select mode="multiple" value={channels} onChange={setChannels} options={REPLAY_CHANNELS} placeholder="选择复盘渠道" />
                  </Form.Item>
                </Col>
              </>
            ) : null}

            {template === "daily_pipeline" ? (
              <>
                {!isPeriodic(schedule) ? (
                  <Col xs={24} md={8}>
                    <Form.Item label="交易日" required>
                      <DatePicker style={{ width: "100%" }} value={tradeDate} onChange={setTradeDate} allowClear={false} placeholder={latestTradeDate ? "选择交易日" : "正在确定最近交易日"} />
                    </Form.Item>
                  </Col>
                ) : null}
                <Col xs={24} md={8}>
                  <Form.Item label="运行模式">
                    <Select value={isPeriodic(schedule) ? "scheduled" : mode} onChange={setMode} disabled={isPeriodic(schedule)} options={[{ value: "manual", label: "手动" }, { value: "scheduled", label: "计划" }]} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={8}>
                  <Form.Item label="交易日校验">
                    <Checkbox checked={force} onChange={(event) => setForce(event.target.checked)}>非交易日强制执行</Checkbox>
                  </Form.Item>
                </Col>
                <Col xs={24} md={8}>
                  <Form.Item
                    label="资金流回补窗口（自然日）"
                    required
                    extra="0 仅当日；30 为目标日及此前 30 个自然日；大于 0 将全市场逐股请求，耗时较长，周期任务每次执行都会回补"
                  >
                    <InputNumber value={fundFlowBackfillDays} onChange={(value) => setFundFlowBackfillDays(value ?? 0)} min={0} max={30} precision={0} style={{ width: "100%" }} aria-label="资金流回补天数" />
                  </Form.Item>
                </Col>
              </>
            ) : null}

            {template === "walk_forward" ? (
              <>
                <Col xs={24} md={12}>
                  <Form.Item label="策略范围" extra="留空复验全部启用中的策略；指定单个策略则只复验该配置。">
                    <Select
                      allowClear
                      value={wfStrategyId}
                      onChange={setWfStrategyId}
                      placeholder="全部启用策略"
                      options={strategies.map((row) => ({ value: row.strategy_id, label: `${row.name} v${row.version} · ${row.status}` }))}
                      notFoundContent={<Empty description="尚无策略，请到策略配置创建" />}
                    />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="折叠数" extra="每个折叠 = 训练段 + 样本外检验段">
                    <InputNumber value={wfFolds} onChange={(value) => setWfFolds(value ?? 4)} min={1} max={12} precision={0} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="训练月数">
                    <InputNumber value={wfTrainMonths} onChange={(value) => setWfTrainMonths(value ?? 6)} min={1} max={36} precision={0} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="样本外月数">
                    <InputNumber value={wfTestMonths} onChange={(value) => setWfTestMonths(value ?? 3)} min={1} max={12} precision={0} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="调仓频率">
                    <Select value={wfRebalance} onChange={setWfRebalance} options={REBALANCE_OPTIONS} />
                  </Form.Item>
                </Col>
              </>
            ) : null}

            {template === "strategy_backtest" ? (
              <>
                <Col xs={24} md={12}>
                  <Form.Item label="策略范围" required>
                    <Radio.Group
                      value={strategyMode}
                      onChange={(event) => setStrategyMode(event.target.value)}
                      options={[
                        { value: "single", label: "指定策略" },
                        { value: "all", label: "全部策略（需二次确认）" },
                      ]}
                    />
                  </Form.Item>
                </Col>
                {strategyMode === "single" ? (
                  <Col xs={24} md={12}>
                    <Form.Item label="策略" required>
                      <Select
                        value={strategyId}
                        onChange={setStrategyId}
                        placeholder="选择激活策略"
                        options={activeStrategies.map((row) => ({ value: row.strategy_id, label: `${row.name} v${row.version} · ${row.status}` }))}
                        notFoundContent={<Empty description="暂无激活策略，请先到策略配置激活" />}
                      />
                    </Form.Item>
                  </Col>
                ) : null}
                <Col xs={24} md={12}>
                  <Form.Item label="回测区间">
                    <DatePicker.RangePicker style={{ width: "100%" }} value={backtestRange} onChange={setBacktestRange} allowEmpty={[true, true]} placeholder={["策略默认开始日", "策略默认结束日"]} />
                  </Form.Item>
                </Col>
                {stockFields}
                <Col xs={12} md={6}>
                  <Form.Item label="调仓频率"><Select value={rebalance} onChange={setRebalance} options={REBALANCE_OPTIONS} /></Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="成交价"><Select value={deal} onChange={setDeal} allowClear options={DEAL_OPTIONS} placeholder="策略默认" /></Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="佣金"><InputNumber value={fee} onChange={setFee} min={0} max={0.01} step={0.0001} style={{ width: "100%" }} placeholder="策略默认" /></Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="印花税"><InputNumber value={stamp} onChange={setStamp} min={0} max={0.01} step={0.0001} style={{ width: "100%" }} placeholder="策略默认" /></Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="滑点"><InputNumber value={slippage} onChange={setSlippage} min={0} max={0.1} step={0.0005} style={{ width: "100%" }} placeholder="策略默认" /></Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="成交占比上限"><InputNumber value={participationCap} onChange={setParticipationCap} min={0} max={1} step={0.01} style={{ width: "100%" }} placeholder="策略默认" /></Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item label="初始资金"><InputNumber value={initialCash} onChange={setInitialCash} min={1} step={10000} style={{ width: "100%" }} placeholder="策略默认" /></Form.Item>
                </Col>
              </>
            ) : null}

            <Col xs={24} md={12}>
              <Form.Item
                label="前置依赖任务"
                extra="可选；所有前置覆盖本次目标日期/区间且成功后才执行，失败或重试期间保持等待。"
              >
                <Select
                  mode="multiple"
                  aria-label="前置依赖任务"
                  value={dependsOnDefinitionIds}
                  onChange={setDependsOnDefinitionIds}
                  options={dependencyOptions}
                  allowClear
                  showSearch
                  optionFilterProp="label"
                  placeholder="不设置前置依赖"
                  notFoundContent={<Empty description="暂无其他任务配置" />}
                />
              </Form.Item>
            </Col>

            <Col xs={24} md={12}>
              <Form.Item label="执行方式" required>
                <Radio.Group
                  value={schedule}
                  onChange={(event) => setSchedule(event.target.value)}
                  options={[
                    { value: "now", label: "立即执行" },
                    { value: "once", label: "单次定时" },
                    ...(template === "strategy_backtest" ? [] : [
                      { value: "daily", label: "每日执行" },
                      { value: "weekly", label: "每周执行" },
                      { value: "monthly", label: "每月执行" },
                    ]),
                  ]}
                />
              </Form.Item>
            </Col>
            {schedule === "once" ? (
              <Col xs={24} md={12}>
                <Form.Item label="计划执行时间" required extra="必须晚于当前时间，仅执行一次">
                  <DatePicker style={{ width: "100%" }} value={runAt} onChange={setRunAt} showTime={{ format: "HH:mm" }} format="YYYY-MM-DD HH:mm" placeholder="选择未来时间" />
                </Form.Item>
              </Col>
            ) : null}
            {isPeriodic(schedule) ? (
              <>
                <Col xs={24} md={8}>
                  <Form.Item label="周期执行时刻" required extra="按 Asia/Shanghai 时区">
                    <TimePicker style={{ width: "100%" }} value={scheduleTime} onChange={setScheduleTime} format="HH:mm" allowClear={false} minuteStep={5} />
                  </Form.Item>
                </Col>
                {schedule === "weekly" ? (
                  <Col xs={24} md={8}>
                    <Form.Item label="每周执行日" required extra="ISO 星期 1～7，可多选">
                      <Select mode="multiple" value={weekdays} onChange={setWeekdays} options={WEEKDAY_OPTIONS} placeholder="选择一个或多个星期" />
                    </Form.Item>
                  </Col>
                ) : null}
                {schedule === "monthly" ? (
                  <Col xs={24} md={8}>
                    <Form.Item label="每月执行日" required extra="小月没有所选日期时，该月不生成任务">
                      <Select value={monthDay} onChange={setMonthDay} options={MONTH_DAY_OPTIONS} showSearch />
                    </Form.Item>
                  </Col>
                ) : null}
                <Col xs={24} md={8}>
                  <Form.Item label="目标日期规则" required>
                    <Select value={dateRule} onChange={setDateRule} options={DATE_RULE_OPTIONS} />
                  </Form.Item>
                </Col>
                {dateRule === "fixed" ? (
                  <Col xs={24} md={8}>
                    <Form.Item label="固定目标日期" required>
                      <DatePicker style={{ width: "100%" }} value={fixedDate} onChange={setFixedDate} allowClear={false} />
                    </Form.Item>
                  </Col>
                ) : null}
                <Col xs={24} md={8}>
                  <Form.Item label="通用日期偏移" required extra={dateRuleHint(dateRule)}>
                    <Space.Compact style={{ width: "100%" }}>
                      <Input value={formatTradeDateOffset(dateOffset)} style={{ width: 70, textAlign: "center" }} readOnly />
                      <InputNumber value={dateOffset} onChange={(value) => setDateOffset(value ?? 0)} min={-30} max={30} precision={0} style={{ width: "calc(100% - 70px)" }} aria-label="日期偏移" disabled={dateRule === "fixed"} />
                    </Space.Compact>
                  </Form.Item>
                </Col>
              </>
            ) : null}
            {template === "daily_ingest" && isPeriodic(schedule) ? (
              <Col xs={24} md={8}>
                <Form.Item label="日线回补窗口（自然日）" required extra="从目标日前 N 个自然日起检查缺口；0 只检查目标日">
                  <InputNumber value={backfillDays} onChange={(value) => setBackfillDays(value ?? 0)} min={0} precision={0} style={{ width: "100%" }} aria-label="日线回补天数" />
                </Form.Item>
              </Col>
            ) : null}
            {template === "replay_ingest" && isPeriodic(schedule) ? (
              <Col xs={24} md={8}>
                <Form.Item label="回补窗口（自然日）" required extra="从目标日前 N 个自然日起检查缺口；0 只检查目标日；手工日期区间不扩张">
                  <InputNumber value={backfillDays} onChange={(value) => setBackfillDays(value ?? 0)} min={0} precision={0} style={{ width: "100%" }} aria-label="复盘回补天数" />
                </Form.Item>
              </Col>
            ) : null}
            {["daily_ingest", "replay_ingest"].includes(template) ? (
              <>
                <Col xs={24} md={8}>
                  <Form.Item label="失败自动重试次数" required extra="0 表示不自动重试，最多 20 次">
                    <InputNumber value={autoRetryLimit} onChange={(value) => setAutoRetryLimit(value ?? 0)} min={0} max={20} precision={0} style={{ width: "100%" }} aria-label="自动重试次数" />
                  </Form.Item>
                </Col>
                <Col xs={24} md={8}>
                  <Form.Item label="自动重试间隔（秒）" required extra="失败后等待该时长再创建下一次执行">
                    <InputNumber value={autoRetryIntervalSeconds} onChange={(value) => setAutoRetryIntervalSeconds(value ?? 0)} min={0} max={86400} precision={0} style={{ width: "100%" }} aria-label="自动重试间隔" />
                  </Form.Item>
                </Col>
              </>
            ) : null}
            <Col span={24}>
              <Form.Item>
                <Space wrap>
                  <Button type="primary" htmlType="submit" loading={submitting}>
                    {editingDefinition ? "保存修改" : `保存${selectedTemplate?.label}配置`}
                  </Button>
                  <Button onClick={closeEditor} disabled={submitting}>取消</Button>
                  <Typography.Text type="secondary">
                    {isPeriodic(schedule)
                      ? "闭市日也会按计划生成执行记录；目标日期按所选规则解析，不按闭市日跳过"
                      : editingDefinition ? "保存只更新配置，不自动执行" : "保存配置后可从下方列表查看最近执行"}
                  </Typography.Text>
                </Space>
              </Form.Item>
            </Col>
          </Row>
        </Form>
      </Modal>

      <Card
        title={`任务配置列表（${definitions.length}）`}
        extra={
          <Space>
            <Button icon={<ReloadOutlined />} onClick={loadDefinitions} loading={definitionsLoading}>刷新</Button>
            <Button type="primary" onClick={openCreate}>新建任务配置</Button>
          </Space>
        }
      >
        {definitionsError ? <Alert type="error" showIcon message="配置列表加载失败" description={definitionsError} style={{ marginBottom: 16 }} /> : null}
        <Table
          rowKey="definition_id"
          loading={definitionsLoading}
          dataSource={definitions}
          columns={definitionColumns}
          scroll={{ x: 1850 }}
          pagination={{ defaultPageSize: 10, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="暂无已保存的任务配置" /> }}
          expandable={{
            expandedRowRender: (definition) => (
              <pre className="json-preview" style={{ margin: 0 }}>{JSON.stringify(definition.params, null, 2)}</pre>
            ),
            rowExpandable: (definition) => Object.keys(definition.params || {}).length > 0,
          }}
        />
      </Card>

      <Modal
        title={runDefinition ? `立即执行“${runDefinition.name}”` : "立即执行"}
        open={Boolean(runDefinition)}
        onOk={runManually}
        onCancel={() => {
          setRunDefinition(null);
          setManualDate(null);
        }}
        confirmLoading={Boolean(runDefinition && operatingId === runDefinition.definition_id)}
        okText="生成执行记录"
        cancelText="取消"
        destroyOnHidden
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Typography.Text>
            本次执行不会改变正常计划的 next_run_at。日期留空时使用配置中的日期或周期规则，指定日期只覆盖本次执行。
          </Typography.Text>
          {runDefinition?.kind === "strategy_backtest" ? (
            <Alert type="info" showIcon message="策略回测使用配置中的固定回测区间，不支持指定目标交易日；留空即可。" />
          ) : null}
          <DatePicker
            style={{ width: "100%" }}
            value={manualDate}
            onChange={setManualDate}
            allowClear
            placeholder="留空按配置，或选择本次目标日期"
            disabled={runDefinition?.kind === "strategy_backtest"}
            aria-label="本次目标日期"
          />
        </Space>
      </Modal>
    </div>
  );
}
