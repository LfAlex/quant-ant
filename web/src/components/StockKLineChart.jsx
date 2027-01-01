import { useCallback, useEffect, useMemo, useState } from "react";
import { Alert, Tag, Typography } from "antd";
import KLineChartView from "./KLineChartView.jsx";
import HoverIntradayCard from "./HoverIntradayCard.jsx";
import MaSettingsButton from "./MaSettingsButton.jsx";
import useStockKline, { isMinutePeriod } from "./useStockKline.js";
import useHoverIntraday from "./useHoverIntraday.js";
import useMaWindows from "../hooks/useMaWindows.js";
import { maWindowsParam } from "../maWindows.js";
import { api } from "../api.js";

export {
  buildCandleTooltip, macdBarStyles, volumeBarStyles,
} from "./KLineChartView.jsx";

function barTimestamp(bar) {
  if (!bar.datetime) return new Date(`${bar.date}T00:00:00+08:00`).getTime();
  const datetime = String(bar.datetime).replace(" ", "T");
  const hasTimezone = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(datetime);
  return new Date(`${datetime}${hasTimezone ? "" : "+08:00"}`).getTime();
}

/** 与首根同级的每页根数，和 useStockKline 的初始 limit 保持一致。 */
export const PAGE_SIZE = 500;

export function shiftDate(isoDate, days) {
  const shifted = new Date(`${isoDate}T00:00:00Z`);
  shifted.setUTCDate(shifted.getUTCDate() + days);
  return shifted.toISOString().slice(0, 10);
}

export function toChartData(bar) {
  const result = { ...bar, timestamp: barTimestamp(bar) };
  Object.entries(bar.ma || {}).forEach(([window, value]) => {
    if (Number.isInteger(Number(window))) result[`ma${window}`] = value;
  });
  return result;
}

const STATUS = {
  connecting: ["连接中", "processing"], connected: ["实时已连接", "success"],
  unavailable: ["实时源不可用，展示历史数据", "warning"],
  disconnected: ["实时连接已断开", "warning"], error: ["实时推送异常", "error"],
  disabled: ["实时已关闭", "default"],
};

/** 把回测成交流水映射成 KLineChartView 买卖点：按交易日对齐 K 线下标。 */
export function backtestTradeMarkers(trades = [], bars = []) {
  const indexByDate = new Map();
  bars.forEach((bar, index) => {
    const day = String(bar.date || bar.datetime || "").slice(0, 10);
    if (day) indexByDate.set(day, index);
  });
  return trades.flatMap((trade) => {
    const index = indexByDate.get(String(trade.trade_date || "").slice(0, 10));
    if (!Number.isInteger(index)) return [];
    const isBuy = trade.side === "buy";
    const exitReason = trade.exit_reason || (isBuy ? undefined : trade.reason);
    const entryReason = trade.entry_reason || (isBuy ? trade.reason : undefined);
    const entryDetail = trade.signal_reason || trade.entry_detail;
    return [{
      action: isBuy ? "buy" : "sell",
      revealed_index: index,
      price: trade.price,
      quantity: trade.quantity,
      fees: { total: trade.fee },
      ...(exitReason ? { exitReason } : {}),
      ...(entryReason ? { entryReason } : {}),
      ...(isBuy && entryDetail ? { entryDetail } : {}),
    }];
  });
}

export default function StockKLineChart({
  symbol, period = "day", indicators, adjust = "qfq", start, end, realtime = true,
  onCrosshairChange, chipDistribution = null, chipLoading = false,
  tradeMarkers = [], fitTradeRange = false, showTradeCost = false, positionCost = null,
  enableDrawing = false, drawingScope = null, baseHeight, fillHeight = false,
  hoverIntraday = false,
}) {
  const [collapsed, setCollapsed] = useState({});
  const [maWindows, setMaWindows] = useMaWindows();
  const minute = isMinutePeriod(period);
  const rawAdjust = minute ? "raw" : adjust;
  const stockDrawingScope = drawingScope ?? `stock|${symbol}|${period}|${rawAdjust}`;
  const [savedDrawings, setSavedDrawings] = useState({ scope: null, items: null });
  const { payload, loading, error, realtimeStatus, loadVersion, increment } = useStockKline({
    symbol,
    period,
    adjust: minute ? "raw" : adjust,
    start,
    end,
    realtime: realtime && !minute,
    maWindows,
  });
  const bars = useMemo(() => payload?.bars || [], [payload]);

  // 个股画线按 标的|周期|复权 持久化；与训练 session 的 scope 完全隔离。
  useEffect(() => {
    if (!enableDrawing) return undefined;
    let cancelled = false;
    setSavedDrawings({ scope: null, items: null });
    api.get(`/api/stocks/${encodeURIComponent(symbol)}/drawings`, {
      period, adjust: rawAdjust,
    })
      .then((result) => {
        if (!cancelled) {
          setSavedDrawings({ scope: stockDrawingScope, items: result?.drawings || [] });
        }
      })
      .catch(() => {
        if (!cancelled) setSavedDrawings({ scope: stockDrawingScope, items: [] });
      });
    return () => {
      cancelled = true;
    };
  }, [enableDrawing, symbol, period, rawAdjust, stockDrawingScope]);

  const saveStockDrawings = useCallback(
    (items) => {
      api.put(
        `/api/stocks/${encodeURIComponent(symbol)}/drawings`,
        { drawings: items },
        { period, adjust: rawAdjust },
      ).catch(() => {});
    },
    [symbol, period, rawAdjust],
  );
  const chartBars = useMemo(() => bars.map(toChartData), [bars]);
  const markers = useMemo(
    () => (tradeMarkers.length ? backtestTradeMarkers(tradeMarkers, bars) : []),
    [tradeMarkers, bars],
  );
  const tradeRange = useMemo(() => {
    if (!fitTradeRange || !markers.length) return null;
    const times = markers.map((marker) => chartBars[marker.revealed_index].timestamp);
    return { first: Math.min(...times), last: Math.max(...times) };
  }, [fitTradeRange, markers, chartBars]);
  const chartIncrement = useMemo(
    () => (increment?.bar ? toChartData(increment.bar) : null), [increment],
  );
  const [statusText, statusColor] = STATUS[realtimeStatus] || STATUS.disabled;

  // 悬停预览只针对日 K：周/月与分钟周期没有对应的单日分时。
  const hoverIntradayActive = hoverIntraday && period === "day";
  const intradayHover = useHoverIntraday(symbol, hoverIntradayActive);
  const handleCrosshair = useCallback((crosshair) => {
    onCrosshairChange?.(crosshair);
    intradayHover.handleCrosshair(crosshair);
  }, [onCrosshairChange, intradayHover.handleCrosshair]);
  // 未启用悬停分时时保持原来的回调引用，避免改变受控视图的既有契约。
  const crosshairHandler = hoverIntradayActive ? handleCrosshair : onCrosshairChange;

  const hoverCard = hoverIntradayActive && intradayHover.hover ? (
    <HoverIntradayCard
      date={intradayHover.hover.date}
      anchorX={intradayHover.hover.x}
      payload={intradayHover.value}
      loading={intradayHover.loading}
      error={intradayHover.error}
    />
  ) : null;

  // 向左拖到底时按日期往前翻页：初始只取最近 PAGE_SIZE 根，历史靠这里补齐。
  // 加载失败只返回空页，图表保留已有数据，不会把画面清空。
  const loadOlder = useCallback(
    async ({ direction, boundary }) => {
      if (direction !== "before" || !boundary) {
        return { bars: [], has_more_before: false };
      }
      const boundaryDate = boundary.date
        || (boundary.datetime ? String(boundary.datetime).slice(0, 10) : null);
      if (!boundaryDate) return { bars: [], has_more_before: false };
      try {
        const page = await api.get(`/api/stocks/${encodeURIComponent(symbol)}/kline`, {
          period,
          adjust: minute ? "raw" : adjust,
          end: shiftDate(boundaryDate, -1),
          limit: PAGE_SIZE,
          ma: maWindowsParam(maWindows),
        });
        const older = (page?.bars || [])
          .map(toChartData)
          .filter((bar) => bar.timestamp < barTimestamp(boundary));
        return { bars: older, has_more_before: older.length >= PAGE_SIZE };
      } catch {
        return { bars: [], has_more_before: false };
      }
    },
    [symbol, period, adjust, minute, maWindows],
  );

  const toolbar = [
    <Tag key="status" color={statusColor}>{statusText}</Tag>,
    payload?.indicator_meta ? (
      <Typography.Text key="indicator-meta" type="secondary">
        指标 {payload.indicator_meta.source} · 缓存 {payload.indicator_meta.cache}
      </Typography.Text>
    ) : null,
    chipDistribution?.as_of ? (
      <Typography.Text
        key="chip-meta"
        type="secondary"
        title="前复权价格 · 历史量价估算，非真实持仓"
      >
        筹码 {chipDistribution.as_of} · 成本 {Number(chipDistribution.average_cost).toFixed(2)}
        · 获利 {Number(chipDistribution.profit_ratio_pct).toFixed(2)}%{chipLoading ? " · 计算中" : ""}
      </Typography.Text>
    ) : chipLoading ? <Tag key="chip-loading">筹码计算中</Tag> : null,
    <MaSettingsButton key="ma-settings" value={maWindows} onChange={setMaWindows} />,
  ];

  return (
    <>
      {fitTradeRange && !loading && !error && markers.length < tradeMarkers.length ? (
        <Alert type="warning" showIcon message={`有 ${tradeMarkers.length - markers.length} 笔成交缺少对应日期的 K 线，请查看下方操作明细。`} />
      ) : null}
      {payload?.warning ? (
        <Alert type="warning" showIcon message={payload.warning} style={{ marginBottom: 12 }} />
      ) : null}
      <KLineChartView
        bars={chartBars}
        indicators={indicators}
        loading={loading}
        error={error}
        collapsed={collapsed}
        onCollapsedChange={setCollapsed}
        dataVersion={loadVersion}
        increment={chartIncrement}
        loadData={loadOlder}
        toolbar={toolbar}
        latestClose={bars.length ? bars[bars.length - 1].close : null}
        onCrosshairChange={crosshairHandler}
        overlay={hoverCard}
        chipDistribution={chipDistribution}
        maWindows={maWindows}
        markers={markers}
        tradeRange={tradeRange}
        showCostSegments={showTradeCost}
        positionCost={positionCost}
        enableDrawing={enableDrawing}
        drawingScope={stockDrawingScope}
        savedDrawings={enableDrawing ? savedDrawings.items : null}
        savedDrawingsScope={enableDrawing ? savedDrawings.scope : null}
        onDrawingsChange={enableDrawing ? saveStockDrawings : null}
        fillHeight={fillHeight}
        baseHeight={baseHeight}
      />
    </>
  );
}
