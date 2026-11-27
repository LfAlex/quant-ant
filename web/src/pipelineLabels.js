/**
 * 日终主链路步骤与另类数据渠道的中文标签。
 *
 * 英文名来自后端 STEP_NAMES（quant/pipeline/daily.py）与 alt_refresh 的通道名，
 * 这里只做展示映射：认不出的名字原样返回，后端新增步骤不会让页面变成空白。
 */

export const STEP_LABELS = {
  ingest: "行情与另类数据入库",
  cross_check: "交叉校验与日历修补",
  adjust: "复权事件修正",
  factors: "因子计算",
  signals: "策略信号生成",
  publish: "发布榜单",
  news: "新闻抓取",
  confirm: "隔日命中验证",
  hit_tracking: "命中跟踪写入",
  decision: "决策卡生成",
  llm_analysis: "AI 研报分析",
  delivery: "交付快照与推送",
};

export const STEP_STATUS = {
  ok: ["success", "成功"],
  warn: ["warning", "有告警"],
  failed: ["error", "失败"],
  skipped: ["default", "跳过"],
  running: ["processing", "执行中"],
  cancelled: ["default", "已取消"],
};

export const CHANNEL_LABELS = {
  fund_flow: "资金流",
  limit_pool: "涨停池",
  margin: "两融明细",
  top_traders: "龙虎榜",
  etf_share: "ETF 份额",
  events: "分红送转事件",
  valuation: "估值",
  financials: "财务报表",
  industry: "行业归属",
  daily: "日线行情",
};

export function stepLabel(name) {
  return STEP_LABELS[name] || name || "-";
}

export function channelLabel(channel) {
  return CHANNEL_LABELS[channel] || channel || "-";
}

/** 复习任务的工作单元是「交易日:渠道」，把渠道换成中文。 */
export function unitLabel(unitKey) {
  if (typeof unitKey !== "string" || !unitKey.includes(":")) return unitKey;
  const [day, channel] = unitKey.split(":");
  const label = CHANNEL_LABELS[channel];
  return label ? `${day} · ${label}` : unitKey;
}

function count(value) {
  return typeof value === "number" ? value.toLocaleString("zh-CN") : "?";
}

/** 把每步的 detail 摘要成一句人话；字段缺失时退化成原文，不抛错。 */
export function describeStep(step) {
  const detail = step?.detail || {};
  switch (step?.name) {
    case "ingest": {
      const alt = detail.alt?.refreshed ? Object.keys(detail.alt.refreshed).length : 0;
      const reuse = detail.daily_sync_reused ? "（复用前置任务日线）" : "";
      return `${count(detail.symbols)} 只标的，日线写入 ${count(detail.written)} 行${reuse}；另类数据 ${alt} 个通道已刷新`;
    }
    case "cross_check": {
      const gaps = detail.calendar_gaps ?? 0;
      return `抽样 ${count(detail.checked)} 只，${count(detail.discrepancies)} 处偏差；日历缺口 ${count(gaps)}，修补 ${count(detail.filled ?? 0)}`;
    }
    case "adjust":
      return `${count(detail.events)} 个复权事件，重算 ${count(detail.recompute_dates)} 个交易日`;
    case "factors":
      return `${count(detail.rows)} 行 / ${count(detail.dates)} 个交易日 / ${count(detail.factors)} 个因子`;
    case "signals":
      return `${count(detail.signals)} 条信号，覆盖 ${count(detail.strategies)} 个策略`;
    case "publish": {
      const market = detail.market || {};
      return `涨停 ${count(market.limit_up)} 只，炸板 ${count(market.limit_break)} 只`;
    }
    case "news":
      return detail.skipped ? "未配置新闻源，已跳过" : "新闻已抓取";
    case "confirm": {
      const stats = detail.stats || {};
      return `${count(Object.keys(stats).length)} 个策略完成隔日验证`;
    }
    case "hit_tracking": {
      const paths = Array.isArray(detail.paths) ? detail.paths.length : 0;
      return `写入 ${count(paths)} 个跟踪分区`;
    }
    case "decision":
      return `${count(detail.cards)} 张决策卡`;
    case "llm_analysis":
      return detail.skipped ? "AI 分析未启用" : `已生成 ${count(detail.count)} 篇`;
    case "delivery": {
      const snapshot = detail.snapshot ? "快照已生成" : "无快照";
      return `${count(detail.strategies)} 个策略，${snapshot}`;
    }
    default:
      return detail && Object.keys(detail).length ? JSON.stringify(detail).slice(0, 80) : "";
  }
}

/** 步骤耗时（秒）；起止缺失时返回 null。 */
export function stepDuration(step) {
  if (!step?.started_at || !step?.finished_at) return null;
  const start = new Date(step.started_at).getTime();
  const end = new Date(step.finished_at).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return null;
  return Math.round((end - start) / 1000);
}

export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined) return "-";
  if (seconds < 60) return `${seconds} 秒`;
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`;
}
