export class ApiError extends Error {
  constructor(message, status, payload) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

function buildUrl(path, params) {
  const url = new URL(path, window.location.origin);
  if (params) {
    for (const [key, value] of Object.entries(params)) {
      if (value !== undefined && value !== null && value !== "") {
        url.searchParams.set(key, value);
      }
    }
  }
  return url.pathname + url.search;
}

export const AUTH_EXPIRED_EVENT = "quant-ant:auth-expired";

async function request(path, { method = "GET", body, params, signal } = {}) {
  const response = await fetch(buildUrl(path, params), {
    method,
    signal,
    credentials: "same-origin",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await response.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/api/auth/")) {
      window.dispatchEvent(new CustomEvent(AUTH_EXPIRED_EVENT));
    }
    const detail = payload && payload.detail;
    let message = `HTTP ${response.status}`;
    if (Array.isArray(detail)) {
      message = detail.join("\n");
    } else if (detail && typeof detail === "object") {
      message = detail.message || detail.code || JSON.stringify(detail);
    } else if (detail) {
      message = detail;
    }
    throw new ApiError(message, response.status, payload);
  }
  return payload;
}

export const api = {
  get: (path, params, options) => request(path, { params, ...options }),
  post: (path, body, params) => request(path, { method: "POST", body, params }),
  put: (path, body, params) => request(path, { method: "PUT", body, params }),
  patch: (path, body, params) => request(path, { method: "PATCH", body, params }),
  del: (path) => request(path, { method: "DELETE" }),
};

export const authApi = {
  status: () => api.get("/api/auth/status"),
  login: (username, password) => api.post("/api/auth/login", { username, password }),
  bootstrap: (payload) => api.post("/api/auth/bootstrap", payload),
  logout: () => api.post("/api/auth/logout"),
  me: () => api.get("/api/auth/me"),
  changePassword: (currentPassword, newPassword) =>
    api.put("/api/auth/password", { current_password: currentPassword, new_password: newPassword }),
  preferences: () => api.get("/api/me/preferences"),
  savePreferences: (settings) => api.put("/api/me/preferences", { settings }),
};

export const adminApi = {
  users: () => api.get("/api/admin/users"),
  createUser: (payload) => api.post("/api/admin/users", payload),
  updateUser: (userId, payload) => api.patch(`/api/admin/users/${userId}`, payload),
  resetPassword: (userId, password) => api.post(`/api/admin/users/${userId}/reset-password`, { password }),
  roles: () => api.get("/api/admin/roles"),
  createRole: (payload) => api.post("/api/admin/roles", payload),
  updateRole: (roleId, payload) => api.patch(`/api/admin/roles/${roleId}`, payload),
  deleteRole: (roleId) => api.del(`/api/admin/roles/${roleId}`),
  setRoleMenus: (roleId, menuIds) => api.put(`/api/admin/roles/${roleId}/menus`, { menu_ids: menuIds }),
  menus: () => api.get("/api/admin/menus"),
  updateMenu: (menuId, payload) => api.patch(`/api/admin/menus/${menuId}`, payload),
  audit: (limit = 50) => api.get("/api/admin/audit", { limit }),
  pipelineLock: () => api.get("/api/admin/pipeline-lock"),
  releasePipelineLock: () => api.post("/api/admin/pipeline-lock/release"),
};

// 票 71：社区舆情只读端点。采集与监听检查走任务中心，前端只管理监听名单。
export const socialAuthors = (params) => api.get("/api/social/authors", params);
export const socialAuthorDetail = (platform, authorId, params) =>
  api.get(`/api/social/authors/${platform}/${authorId}`, params);
export const socialHotPosts = (params) => api.get("/api/social/posts/hot", params);
export const socialStockPosts = (symbol, params) =>
  api.get(`/api/social/stock/${symbol}/posts`, params);
export const socialStockTopics = (symbol, params) =>
  api.get(`/api/social/stock/${symbol}/topics`, params);
export const socialPostComments = (symbol, postId, params) =>
  api.get(`/api/social/stock/${symbol}/posts/${postId}/comments`, params);
export const socialStockHeat = (symbol, params) =>
  api.get(`/api/social/stock/${symbol}/heat`, params);
export const socialStockCoverage = (symbol) =>
  api.get(`/api/social/stock/${symbol}/coverage`);
export const socialSignals = (params) => api.get("/api/social/signals", params);
export const socialStockSignal = (symbol, params) =>
  api.get(`/api/social/stock/${symbol}/signal`, params);
export const socialRuns = (params) => api.get("/api/social/runs", params);
export const socialHotStocks = (params) => api.get("/api/social/hot-stocks", params);
export const socialHotConcepts = (params) => api.get("/api/social/hot-concepts", params);
export const socialAuthorStocks = (platform, authorId, params) =>
  api.get(`/api/social/authors/${platform}/${authorId}/stocks`, params);
export const socialWatchList = (params) => api.get("/api/social/watch", params);
export const socialWatchAdd = (payload) => api.post("/api/social/watch", payload);
export const socialWatchRemove = (platform, authorId) =>
  api.del(`/api/social/watch/${platform}/${authorId}`);
export const socialWatchCheck = (params = {}) =>
  api.post("/api/tasks", { template: "social_watch", params });

// P0：模拟组合（跟随启用策略回放最近 90 个交易日）
export const paperPortfolios = () => api.get("/api/paper/portfolios");
export const paperPortfolioDetail = (portfolioId) =>
  api.get(`/api/paper/portfolios/${portfolioId}`);
export const paperSymbolTrades = (portfolioId, symbol) =>
  api.get(`/api/paper/portfolios/${portfolioId}/symbols/${encodeURIComponent(symbol)}/trades`);
export const paperPortfolioTrades = (portfolioId, params = {}) =>
  api.get(`/api/paper/portfolios/${portfolioId}/trades`, params);
export const paperRebuild = (params) => api.post("/api/paper/rebuild", undefined, params);

// P0-2：策略健康与站内提醒
export const strategyHealth = () => api.get("/api/strategy/health");
export const evaluateStrategyHealth = () => api.post("/api/strategy/health/evaluate");
export const dailyBrief = (today) =>
  api.get("/api/brief", today ? { today } : undefined);
export const dataQuality = (params) => api.get("/api/data/quality", params);
export const alerts = (params) => api.get("/api/alerts", params);
export const readAlert = (alertId) => api.post(`/api/alerts/${alertId}/read`);
export const readAllAlerts = () => api.post("/api/alerts/read-all");

// P1-4：提醒中心规则与外部渠道订阅
export const alertRules = () => api.get("/api/alerts/rules");
export const runAlertRules = () => api.post("/api/alerts/rules/run");
export const updateAlertRule = (ruleKey, enabled) =>
  api.post(`/api/alerts/rules/${ruleKey}`, { enabled });
export const alertSubscriptions = () => api.get("/api/alerts/subscriptions");
export const updateAlertSubscriptions = (kind, channels) =>
  api.put(`/api/alerts/subscriptions/${kind}`, { channels });

// P2-7：研究笔记与档案（决策报告自动归档，可按类型/标的检索）
export const researchArchives = (params) => api.get("/api/research/archives", params);
export const researchArchive = (archiveId) => api.get(`/api/research/archives/${archiveId}`);
export const archiveDecision = (tradeDate) =>
  api.post(`/api/research/archives/decision/${tradeDate}`);
export const researchNotes = (params) => api.get("/api/research/notes", params);
export const researchNoteCreate = (payload) => api.post("/api/research/notes", payload);
export const researchNoteUpdate = (noteId, payload) =>
  api.patch(`/api/research/notes/${noteId}`, payload);
export const researchNoteDelete = (noteId) => api.del(`/api/research/notes/${noteId}`);

// P2-8：AI 反馈与模型对比（反馈只做人工抽检展示，不进入信号/回测/交易）
export const llmModelComparison = (params) => api.get("/api/llm/model-comparison", params);
export const llmFeedbackList = (params) => api.get("/api/llm/feedback", params);
export const llmFeedbackCreate = (analysisId, payload) =>
  api.post(`/api/llm/analyses/${analysisId}/feedback`, payload);
export const llmFeedbackDelete = (analysisId) =>
  api.del(`/api/llm/analyses/${analysisId}/feedback`);

// P2-9：策略 walk-forward 复验（固定配置滚动样本外，失效提示退役或重调）
export const walkForwardRuns = (params) => api.get("/api/strategy/walk-forward", params);
export const walkForwardRun = (wfId) => api.get(`/api/strategy/walk-forward/${wfId}`);
export const walkForwardStart = (strategyId) =>
  api.post(`/api/strategies/${strategyId}/walk-forward`);

// AI 研究（票 114）：研究项目、候选、报告、诊断与产物
export const labCreate = (body) => api.post("/api/lab/campaigns", body);
export const labIterations = (id) => api.get(`/api/lab/campaigns/${id}/iterations`);
export const labCampaigns = (params) => api.get("/api/lab/campaigns", params);
export const labCampaign = (campaignId) => api.get(`/api/lab/campaigns/${campaignId}`);
export const labCampaignStart = (campaignId) =>
  api.post(`/api/lab/campaigns/${campaignId}/start`);
export const labCampaignPause = (campaignId) =>
  api.post(`/api/lab/campaigns/${campaignId}/pause`);
export const labCampaignStop = (campaignId) =>
  api.post(`/api/lab/campaigns/${campaignId}/stop`);
export const labCampaignReport = (campaignId, params) =>
  api.get(`/api/lab/campaigns/${campaignId}/report`, params);
export const labCampaignDiagnostics = (campaignId, params) =>
  api.get(`/api/lab/campaigns/${campaignId}/diagnostics`, params);
export const labTrials = (params) => api.get("/api/lab/trials", params);
export const labTrial = (trialId) => api.get(`/api/lab/trials/${trialId}`);
export const labTrialDiagnostics = (trialId) =>
  api.get(`/api/lab/trials/${trialId}/diagnostics`);
export const labUsage = (params) => api.get("/api/lab/usage", params);
export const labPublishes = (params) => api.get("/api/lab/publish", params);
export const labPublishPreview = (payload) => api.post("/api/lab/publish/preview", payload);
export const labPublishApproval = (payload) => api.post("/api/lab/publish/approvals", payload);
export const labPublish = (payload) => api.post("/api/lab/publish", payload);
export const labRollback = (payload) => api.post("/api/lab/rollback", payload);
export const labArtifactPath = (trialId, artifactId) =>
  `/api/lab/trials/${trialId}/artifacts/${artifactId}`;

export function downloadJson(filename, payload) {
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

export async function downloadPdf(path, { params, filename } = {}) {
  const response = await fetch(buildUrl(path, params), { credentials: "same-origin" });
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const payload = await response.json();
      const value = payload && payload.detail;
      detail = typeof value === "string" ? value : value?.message || JSON.stringify(value);
    } catch {
      // 非 JSON 错误响应，保留状态码
    }
    throw new ApiError(detail, response.status, null);
  }
  const disposition = response.headers.get("content-disposition") || "";
  const match = /filename="?([^";]+)"?/.exec(disposition);
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename || (match ? match[1] : "report.pdf");
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

export function errorText(error) {
  if (error instanceof ApiError) {
    return error.message;
  }
  return error?.message || String(error);
}

export function compactParams(params) {
  return Object.fromEntries(
    Object.entries(params).filter(
      ([, value]) => value !== undefined && value !== null && value !== ""
    )
  );
}
