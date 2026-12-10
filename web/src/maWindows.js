export const DEFAULT_MA_WINDOWS = [5, 10, 20, 60];
export const MA_WINDOW_PRESETS = [3, 5, 8, 10, 13, 20, 30, 40, 60, 80, 120, 160];
export const MIN_MA_WINDOW = 1;
export const MAX_MA_WINDOW = 250;
export const MAX_MA_WINDOWS = 6;
const STORAGE_KEY = "quant-ant:ma-windows";

export function normalizeMaWindows(values) {
  const parsed = [...new Set(
    (Array.isArray(values) ? values : [])
      .map((value) => Number(value))
      .filter((value) => Number.isInteger(value)
        && value >= MIN_MA_WINDOW && value <= MAX_MA_WINDOW),
  )].sort((left, right) => left - right);
  return parsed.length ? parsed.slice(0, MAX_MA_WINDOWS) : [...DEFAULT_MA_WINDOWS];
}

export function saveMaWindows(values) {
  const normalized = normalizeMaWindows(values);
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(normalized));
  } catch {
    // 隐私模式等存储不可用时仅本次会话生效
  }
  return normalized;
}

export function loadMaWindows() {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return saveMaWindows(DEFAULT_MA_WINDOWS);
    return normalizeMaWindows(JSON.parse(raw));
  } catch {
    return [...DEFAULT_MA_WINDOWS];
  }
}

export function maWindowsParam(windows) {
  return normalizeMaWindows(windows).join(",");
}
