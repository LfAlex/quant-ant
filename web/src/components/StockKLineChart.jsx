import { useCallback, useMemo, useState } from "react";
import { Alert, Tag, Typography } from "antd";
import KLineChartView from "./KLineChartView.jsx";
import useStockKline, { isMinutePeriod } from "./useStockKline.js";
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
  return {
    ...bar,
    timestamp: barTimestamp(bar),
    ma5: bar.ma?.["5"], ma10: bar.ma?.["10"], ma20: bar.ma?.["20"], ma60: bar.ma?.["60"],
  };
}

const STATUS = {
  connecting: ["连接中", "processing"], connected: ["实时已连接", "success"],
  unavailable: ["实时源不可用，展示历史数据", "warning"],
  disconnected: ["实时连接已断开", "warning"], error: ["实时推送异常", "error"],
  disabled: ["实时已关闭", "default"],
};

export default function StockKLineChart({
  symbol, period = "day", indicators, adjust = "qfq", start, end, realtime = true,
  onCrosshairChange, chipDistribution = null, chipLoading = false,
}) {
  const [collapsed, setCollapsed] = useState({});
  const minute = isMinutePeriod(period);
  const { payload, loading, error, realtimeStatus, loadVersion, increment } = useStockKline({
    symbol, period, adjust: minute ? "raw" : adjust, start, end, realtime: realtime && !minute,
  });
  const bars = useMemo(() => payload?.bars || [], [payload]);
  const chartBars = useMemo(() => bars.map(toChartData), [bars]);
  const chartIncrement = useMemo(
    () => (increment?.bar ? toChartData(increment.bar) : null), [increment],
  );
  const [statusText, statusColor] = STATUS[realtimeStatus] || STATUS.disabled;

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
        });
        const older = (page?.bars || [])
          .map(toChartData)
          .filter((bar) => bar.timestamp < barTimestamp(boundary));
        return { bars: older, has_more_before: older.length >= PAGE_SIZE };
      } catch {
        return { bars: [], has_more_before: false };
      }
    },
    [symbol, period, adjust, minute],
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
  ];

  return (
    <>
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
        onCrosshairChange={onCrosshairChange}
        chipDistribution={chipDistribution}
      />
    </>
  );
}
