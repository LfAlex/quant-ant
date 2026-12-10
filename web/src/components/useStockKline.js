import { useCallback, useEffect, useRef, useState } from "react";
import { api, errorText } from "../api.js";
import { DEFAULT_MA_WINDOWS, maWindowsParam } from "../maWindows.js";

export const MINUTE_PERIODS = ["1", "5", "10", "15", "30", "60"];

export function isMinutePeriod(period) {
  return MINUTE_PERIODS.includes(String(period));
}

function barKey(bar) {
  return bar?.datetime || bar?.date;
}

export function upsertKlineBar(bars, bar) {
  const key = barKey(bar);
  if (!key) return { bars, action: "ignore" };
  const index = bars.findIndex((item) => barKey(item) === key);
  if (index >= 0) {
    if (JSON.stringify(bars[index]) === JSON.stringify(bar)) return { bars, action: "ignore" };
    const next = [...bars];
    next[index] = bar;
    return { bars: next, action: "upsert" };
  }
  if (bars.length && key < barKey(bars[bars.length - 1])) return { bars, action: "ignore" };
  return { bars: [...bars, bar], action: "append" };
}

export function reduceKlineMessage(state, message) {
  if (message.type === "reset") return { ...state, action: "reset", lastSeq: 0 };
  if (message.type !== "bar") return { ...state, action: "ignore" };
  const seq = Number(message.seq || 0);
  if (seq <= state.lastSeq) return { ...state, action: "ignore" };
  if (state.lastSeq > 0 && seq !== state.lastSeq + 1) {
    return { ...state, action: "reset", lastSeq: 0 };
  }
  const result = upsertKlineBar(state.bars, message.bar);
  return { ...state, ...result, lastSeq: seq };
}

function socketUrl(symbol, period, adjust, ma) {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const query = new URLSearchParams({ view: "kline", period, adjust, ma });
  return `${protocol}//${window.location.host}/ws/stocks/${encodeURIComponent(symbol)}/bars?${query}`;
}

export default function useStockKline({
  symbol, period, adjust, start, end, realtime = true, maWindows = DEFAULT_MA_WINDOWS,
}) {
  const minute = isMinutePeriod(period);
  const requestAdjust = minute ? "raw" : adjust;
  const ma = maWindowsParam(maWindows);
  const realtimeEnabled = realtime && !minute && period !== "intraday";
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [realtimeStatus, setRealtimeStatus] = useState(realtimeEnabled ? "connecting" : "disabled");
  const [loadVersion, setLoadVersion] = useState(0);
  const [increment, setIncrement] = useState(null);
  const payloadRef = useRef(null);
  const requestRef = useRef(0);
  const reloadRef = useRef(null);

  const load = useCallback(async () => {
    const requestId = ++requestRef.current;
    setLoading(true);
    setError(null);
    try {
      const result = await api.get(`/api/stocks/${encodeURIComponent(symbol)}/kline`, {
        period, adjust: requestAdjust, start, end, limit: 500, ma,
      });
      if (requestId !== requestRef.current) return;
      payloadRef.current = result;
      setPayload(result);
      setIncrement(null);
      setLoadVersion((value) => value + 1);
    } catch (reason) {
      if (requestId === requestRef.current) setError(errorText(reason));
    } finally {
      if (requestId === requestRef.current) setLoading(false);
    }
  }, [symbol, period, requestAdjust, start, end, ma]);
  reloadRef.current = load;

  useEffect(() => {
    load();
    return () => { requestRef.current += 1; };
  }, [load, realtimeEnabled]);

  useEffect(() => {
    setRealtimeStatus(realtimeEnabled ? "connecting" : "disabled");
    if (!realtimeEnabled) return undefined;
    let disposed = false;
    let socket = null;
    let retry = null;
    let lastSeq = 0;
    let unavailable = false;

    const connect = () => {
      if (disposed) return;
      setRealtimeStatus("connecting");
      socket = new WebSocket(socketUrl(symbol, period, requestAdjust, ma));
      socket.onopen = () => { lastSeq = 0; };
      socket.onmessage = (event) => {
        if (disposed) return;
        let message;
        try { message = JSON.parse(event.data); } catch { return; }
        if (message.type === "status" && message.status === "unavailable") {
          unavailable = true;
          setRealtimeStatus("unavailable");
          return;
        }
        if (message.type === "ready") {
          setRealtimeStatus("connected");
          return;
        }
        if (message.type === "status" && message.status === "error") {
          setRealtimeStatus("error");
          return;
        }
        const current = payloadRef.current;
        if (!current) return;
        const reduced = reduceKlineMessage(
          { bars: current.bars || [], lastSeq }, message,
        );
        if (reduced.action === "reset") {
          socket?.close();
          reloadRef.current?.();
          return;
        }
        if (reduced.action === "ignore") return;
        lastSeq = reduced.lastSeq;
        const next = { ...current, bars: reduced.bars };
        payloadRef.current = next;
        setPayload(next);
        setIncrement({ bar: message.bar, action: reduced.action, version: message.seq });
      };
      socket.onclose = () => {
        if (disposed) return;
        setRealtimeStatus(unavailable ? "unavailable" : "disconnected");
        if (!unavailable) retry = window.setTimeout(connect, 3000);
      };
      socket.onerror = () => socket?.close();
    };
    connect();
    return () => {
      disposed = true;
      if (retry) window.clearTimeout(retry);
      socket?.close();
    };
  }, [symbol, period, requestAdjust, realtimeEnabled, ma]);

  return { payload, loading, error, realtimeStatus, loadVersion, increment, reload: load };
}
