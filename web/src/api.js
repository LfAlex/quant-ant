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

async function request(path, { method = "GET", body, params } = {}) {
  const response = await fetch(buildUrl(path, params), {
    method,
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
    const detail = payload && payload.detail;
    const message = Array.isArray(detail)
      ? detail.join("\n")
      : detail || `HTTP ${response.status}`;
    throw new ApiError(message, response.status, payload);
  }
  return payload;
}

export const api = {
  get: (path, params) => request(path, { params }),
  post: (path, body, params) => request(path, { method: "POST", body, params }),
  patch: (path, body, params) => request(path, { method: "PATCH", body, params }),
  del: (path) => request(path, { method: "DELETE" }),
};

// 票 71：社区舆情只读端点。采集走脚本与调度，前端不触发写入。
export const socialAuthors = (params) => api.get("/api/social/authors", params);
export const socialAuthorDetail = (platform, authorId, params) =>
  api.get(`/api/social/authors/${platform}/${authorId}`, params);
export const socialStockPosts = (symbol, params) =>
  api.get(`/api/social/stock/${symbol}/posts`, params);
export const socialStockHeat = (symbol, params) =>
  api.get(`/api/social/stock/${symbol}/heat`, params);
export const socialRuns = (params) => api.get("/api/social/runs", params);

export async function downloadPdf(path, { params, filename } = {}) {
  const response = await fetch(buildUrl(path, params));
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
