import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";
import { crosshairTradeDate } from "./stockChips.js";

// 日 K 悬停预览当日分时：按交易日缓存，切换只发一次请求，请求失败静默保留图表。
export function useHoverIntraday(symbol, enabled) {
  const [hover, setHover] = useState(null);
  const [entry, setEntry] = useState(null);
  const [errorEntry, setErrorEntry] = useState(null);
  const [loading, setLoading] = useState(false);
  const cacheRef = useRef(new Map());
  const requestRef = useRef(0);
  const timerRef = useRef(null);
  const dateRef = useRef(null);

  useEffect(() => {
    window.clearTimeout(timerRef.current);
    cacheRef.current.clear();
    dateRef.current = null;
    requestRef.current += 1;
    setHover(null);
    setEntry(null);
    setErrorEntry(null);
    setLoading(false);
  }, [symbol, enabled]);

  useEffect(() => () => window.clearTimeout(timerRef.current), []);

  const handleCrosshair = useCallback((crosshair) => {
    if (!enabled || !symbol) return;
    const date = crosshairTradeDate(crosshair);
    const x = Number(crosshair?.realX ?? crosshair?.x);
    if (!date || !Number.isFinite(x)) {
      window.clearTimeout(timerRef.current);
      dateRef.current = null;
      requestRef.current += 1;
      setHover(null);
      setLoading(false);
      return;
    }
    // realX 是吸附到 K 线后的横坐标：同一根内移动不触发重新定位。
    setHover({ date, x });
    if (date === dateRef.current) return;
    dateRef.current = date;
    window.clearTimeout(timerRef.current);
    const cached = cacheRef.current.get(date);
    if (cached) {
      setEntry({ date, value: cached });
      setErrorEntry(null);
      setLoading(false);
      return;
    }
    const requestId = ++requestRef.current;
    setLoading(true);
    timerRef.current = window.setTimeout(() => {
      api.get(`/api/stocks/${encodeURIComponent(symbol)}/intraday`, { date })
        .then((value) => {
          if (requestId !== requestRef.current) return;
          cacheRef.current.set(date, value || { points: [] });
          setEntry({ date, value: value || { points: [] } });
          setErrorEntry(null);
        })
        .catch((error) => {
          if (requestId !== requestRef.current) return;
          setEntry(null);
          setErrorEntry({ date, message: error?.message || String(error) });
        })
        .finally(() => {
          if (requestId === requestRef.current) setLoading(false);
        });
    }, 120);
  }, [symbol, enabled]);

  const value = entry && hover && entry.date === hover.date ? entry.value : null;
  const error = errorEntry && hover && errorEntry.date === hover.date ? errorEntry.message : null;

  return { hover, value, error, loading, handleCrosshair };
}

export default useHoverIntraday;
