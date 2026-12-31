// 票 114：研究项目三页共用的状态、预算与配置 diff 工具。
export const CAMPAIGN_STATUS = {
  draft: { text: "草稿", color: "default" },
  running: { text: "运行中", color: "processing" },
  paused: { text: "已暂停", color: "warning" },
  budget_exceeded: { text: "预算用尽", color: "error" },
  converged: { text: "已收敛", color: "success" },
  awaiting_review: { text: "待评审", color: "gold" },
  completed: { text: "已完成", color: "success" },
  rejected: { text: "已拒绝", color: "default" },
};

export const TRIAL_STATUS = {
  received: { text: "已接收", color: "default" },
  validated: { text: "已校验", color: "default" },
  queued: { text: "排队中", color: "processing" },
  running: { text: "回测中", color: "processing" },
  succeeded: { text: "已成功", color: "success" },
  failed: { text: "失败", color: "error" },
  cancelled: { text: "已取消", color: "warning" },
  scored: { text: "已评分", color: "success" },
  skipped: { text: "已跳过", color: "default" },
};

export const BUDGET_DIMENSIONS = [
  { key: "trials", label: "实验数" },
  { key: "tokens", label: "Token" },
  { key: "cost_cny", label: "费用(元)" },
  { key: "cpu_hours", label: "CPU 小时" },
  { key: "wallclock_hours", label: "墙钟小时" },
  { key: "publish_count", label: "发布次数" },
];

export const DATA_UNAVAILABLE_CODES = new Set(["DATA_INSUFFICIENT", "DATA_UNAVAILABLE"]);

export function campaignStatus(status) {
  return CAMPAIGN_STATUS[status] || { text: status || "-", color: "default" };
}

export function trialStatus(status) {
  return TRIAL_STATUS[status] || { text: status || "-", color: "default" };
}

export function budgetItems(budget, usage) {
  const items = [];
  for (const dimension of BUDGET_DIMENSIONS) {
    const limit = Number(budget?.[dimension.key] ?? 0);
    if (!(limit > 0)) continue;
    const used = Number(usage?.[dimension.key] ?? 0);
    items.push({
      ...dimension,
      limit,
      used,
      ratio: used / limit,
    });
  }
  return items;
}

export function budgetLevel(items) {
  const worst = items.reduce((max, item) => Math.max(max, item.ratio), 0);
  if (worst >= 1) return "exhausted";
  if (worst >= 0.95) return "experiments_stopped";
  if (worst >= 0.85) return "branch_paused";
  if (worst >= 0.7) return "warn";
  return "ok";
}

export function budgetColor(ratio) {
  if (ratio >= 0.95) return "#cf1322";
  if (ratio >= 0.85) return "#d46b08";
  if (ratio >= 0.7) return "#d4b106";
  return "#3f8600";
}

export function pct(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

export function num(value, digits = 3) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toFixed(digits);
}

export function formatTime(value) {
  if (!value) return "-";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return String(value);
  return parsed.toLocaleString("zh-CN", { hour12: false });
}

export function isDataUnavailable(errorCode) {
  return DATA_UNAVAILABLE_CODES.has(String(errorCode || ""));
}

export const PUBLISH_MODES = {
  normal: { text: "普通", color: "blue" },
  rebase: { text: "重基", color: "orange" },
  rollback: { text: "回滚", color: "purple" },
};

export const APPROVAL_MODES = {
  degraded_single: { text: "降级单人", color: "gold" },
  dual: { text: "双人", color: "green" },
};

export function publishMode(mode) {
  return PUBLISH_MODES[mode] || { text: mode || "-", color: "default" };
}

export function approvalMode(mode) {
  return APPROVAL_MODES[mode] || { text: mode || "-", color: "default" };
}

export function shortHash(value, size = 10) {
  if (!value) return "-";
  const text = String(value);
  return text.length > size ? `${text.slice(0, size)}…` : text;
}

function isPlainObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

export function formatDiffValue(value) {
  if (value === undefined) return "（移除）";
  if (value === null) return "null";
  if (typeof value === "string") return value;
  return JSON.stringify(value);
}

// 对比基线与候选配置：对象逐层下钻，数组/标量按叶子值比较。
export function configDiff(baseline, candidate, prefix = "") {
  const before = isPlainObject(baseline) ? baseline : {};
  const after = isPlainObject(candidate) ? candidate : {};
  const keys = [...new Set([...Object.keys(before), ...Object.keys(after)])].sort();
  const changes = [];
  for (const key of keys) {
    const path = prefix ? `${prefix}.${key}` : key;
    const left = before[key];
    const right = after[key];
    if (isPlainObject(left) && isPlainObject(right)) {
      changes.push(...configDiff(left, right, path));
      continue;
    }
    if (JSON.stringify(left) !== JSON.stringify(right)) {
      changes.push({ path, before: left, after: right });
    }
  }
  return changes;
}

export function metricSummary(metrics) {
  if (!metrics || typeof metrics !== "object") return "-";
  const sharpe = metrics.sharpe_ratio ?? metrics.sharpe;
  const annual = metrics.annualized_return;
  const drawdown = metrics.max_drawdown;
  const parts = [];
  if (sharpe !== undefined && sharpe !== null) parts.push(`夏普 ${num(sharpe, 2)}`);
  if (annual !== undefined && annual !== null) parts.push(`年化 ${pct(annual)}`);
  if (drawdown !== undefined && drawdown !== null) parts.push(`回撤 ${pct(drawdown)}`);
  return parts.length ? parts.join(" · ") : "-";
}

export function latestPublishByCampaign(records) {
  const latest = new Map();
  for (const record of records || []) {
    if (record.campaign_id === null || record.campaign_id === undefined) continue;
    const current = latest.get(record.campaign_id);
    if (!current || Number(record.publish_id) > Number(current.publish_id)) {
      latest.set(record.campaign_id, record);
    }
  }
  return latest;
}

export function candidateByTrial(candidates, trialId) {
  return (candidates || []).find((item) => Number(item.trial_id) === Number(trialId)) || null;
}

export function verdictInfo(verdict) {
  if (verdict === "ok") return { text: "通过", color: "success" };
  if (verdict === "insufficient") return { text: "样本不足", color: "warning" };
  if (verdict === "indeterminate") return { text: "不可判定", color: "default" };
  return verdict ? { text: verdict, color: "default" } : { text: "-", color: "default" };
}
