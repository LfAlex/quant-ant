// 复盘归因页的前端结果缓存（按交易日）。
// 模块级而非组件 state：从其它页面切回 /replay 时组件重新挂载也能命中，零请求。
// 后端另有按 (模板, 交易日, 数据版本) 的结果缓存，补数后版本变化会自动失效；
// 这里的缓存由页面「刷新」按钮强制清除，避免补数后同会话内一直读旧值。

const PAYLOAD_CACHE = new Map();
const INFLIGHT = new Map();

export const REPLAY_CACHE_LIMIT = 12;

export function cachedReplay(day) {
  return PAYLOAD_CACHE.get(day) || null;
}

export function rememberReplay(day, payload) {
  PAYLOAD_CACHE.delete(day);
  PAYLOAD_CACHE.set(day, payload);
  while (PAYLOAD_CACHE.size > REPLAY_CACHE_LIMIT) {
    PAYLOAD_CACHE.delete(PAYLOAD_CACHE.keys().next().value);
  }
}

export function replayInFlight(day) {
  return INFLIGHT.get(day) || null;
}

export function rememberInFlight(day, promise) {
  // 同交易日已有在途请求时直接复用，调用方无需自己保证不重复发起。
  const existing = INFLIGHT.get(day);
  if (existing) return existing;
  const wrapped = promise.finally(() => {
    // 只删除自己，避免旧请求完成时误删后发起的新请求
    if (INFLIGHT.get(day) === wrapped) INFLIGHT.delete(day);
  });
  INFLIGHT.set(day, wrapped);
  return wrapped;
}

export function clearReplayCache(day = null) {
  if (day) PAYLOAD_CACHE.delete(day);
  else PAYLOAD_CACHE.clear();
}

export function replayCacheSize() {
  return PAYLOAD_CACHE.size;
}
