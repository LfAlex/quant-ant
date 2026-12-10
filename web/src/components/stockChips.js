import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api.js";

export function crosshairTradeDate(crosshair) {
  const bar = crosshair?.kLineData;
  if (bar?.date) return bar.date;
  return bar?.datetime ? String(bar.datetime).slice(0, 10) : null;
}

// 个股筹码：初始按 end 取一次，悬停切换交易日时走缓存 + 防抖请求。
// 筹码只是辅助信息，请求失败时静默保留 K 线可用性。
export function useStockChips(symbol, end = null) {
  const [chips, setChips] = useState(null);
  const [chipLoading, setChipLoading] = useState(true);
  const cacheRef = useRef(new Map());
  const requestRef = useRef(0);
  const timerRef = useRef(null);
  const dateRef = useRef(null);

  useEffect(() => {
    if (!symbol) return undefined;
    const requestId = ++requestRef.current;
    window.clearTimeout(timerRef.current);
    cacheRef.current.clear();
    dateRef.current = null;
    setChips(null);
    setChipLoading(true);
    api.get(
      `/api/stocks/${encodeURIComponent(symbol)}/chip-distribution`,
      end ? { end } : undefined,
    )
      .then((value) => {
        if (requestId !== requestRef.current) return;
        setChips(value || null);
        if (value?.as_of) {
          cacheRef.current.set(value.as_of, value);
          dateRef.current = value.as_of;
        }
      })
      .catch(() => {})
      .finally(() => {
        if (requestId === requestRef.current) setChipLoading(false);
      });
    return () => {
      window.clearTimeout(timerRef.current);
    };
  }, [symbol, end]);

  const handleCrosshair = useCallback((crosshair) => {
    if (!symbol) return;
    const date = crosshairTradeDate(crosshair);
    if (!date || date === dateRef.current) return;
    dateRef.current = date;
    window.clearTimeout(timerRef.current);
    const requestId = ++requestRef.current;
    const cached = cacheRef.current.get(date);
    if (cached) {
      setChips(cached);
      setChipLoading(false);
      return;
    }
    setChipLoading(true);
    timerRef.current = window.setTimeout(() => {
      api.get(`/api/stocks/${encodeURIComponent(symbol)}/chip-distribution`, { end: date })
        .then((value) => {
          if (requestId !== requestRef.current) return;
          cacheRef.current.set(date, value);
          if (value?.as_of) cacheRef.current.set(value.as_of, value);
          dateRef.current = value.as_of || date;
          setChips(value);
        })
        .catch(() => {})
        .finally(() => {
          if (requestId === requestRef.current) setChipLoading(false);
        });
    }, 120);
  }, [symbol]);

  return { chips, chipLoading, handleCrosshair };
}
