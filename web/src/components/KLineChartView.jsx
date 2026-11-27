import { useEffect, useRef } from "react";
import { Alert, Button, Empty, Space } from "antd";
import {
  dispose, init, registerIndicator, registerOverlay,
} from "klinecharts";

const UP = "#d9363e";
const DOWN = "#159a75";
const COLORS = ["#f5222d", "#fa8c16", "#1677ff", "#722ed1"];
const TRADE_MARKER = "CONTROLLED_TRADE_MARKER";
const TRADE_MARKER_GROUP = "controlled-trade-markers";
const TRAINING_BOUNDARY = "TRAINING_BOUNDARY";
const TRAINING_BOUNDARY_GROUP = "training-boundaries";
const CHIP_DISTRIBUTION = "CHIP_DISTRIBUTION";
const CHIP_DISTRIBUTION_GROUP = "chip-distribution";
const EMPTY_MARKERS = [];
let registered = false;

export function buildChipDistributionFigures(payload, bounding, yAxis) {
  const points = (payload?.points || []).filter((item) => (
    Number.isFinite(Number(item.price)) && Number(item.weight_pct) > 0
  ));
  if (!points.length || !yAxis) return [];
  const maxWeight = Math.max(...points.map((item) => Number(item.weight_pct)));
  const maxWidth = Math.min(180, bounding.width * 0.28);
  const height = Math.max(2, Math.min(6, bounding.height / 80));
  const left = bounding.width - maxWidth - 4;
  return points.flatMap((item) => {
    const priceY = yAxis.convertToPixel(Number(item.price));
    if (!Number.isFinite(priceY) || priceY < 0 || priceY > bounding.height) return [];
    const width = Math.max(1, Number(item.weight_pct) / maxWeight * maxWidth);
    return [{
      type: "rect",
      ignoreEvent: true,
      attrs: {
        x: left,
        y: Math.max(0, Math.min(bounding.height - height, priceY - height / 2)),
        width,
        height,
      },
      styles: { style: "fill", color: "rgba(91, 143, 249, 0.72)" },
    }];
  });
}

function registerBackendIndicators() {
  if (registered) return;
  const template = (name, shortName, figures, calc) => ({
    name, shortName, figures, calc: (dataList) => dataList.map(calc),
  });
  registerIndicator(template("BACKEND_MA", "MA", [5, 10, 20, 60].map((window) => ({
    key: `ma${window}`, title: `MA${window}: `, type: "line",
  })), (data) => Object.fromEntries([5, 10, 20, 60].map((window) => [`ma${window}`, data[`ma${window}`]]))));
  registerIndicator(template("BACKEND_BOLL", "BOLL(20,2)", ["mid", "upper", "lower"].map((key) => ({
    key: `boll_${key}`, title: `${key.toUpperCase()}: `, type: "line",
  })), (data) => ({
    boll_mid: data.boll_mid, boll_upper: data.boll_upper, boll_lower: data.boll_lower,
  })));
  registerIndicator(template("BACKEND_VOL", "VOL(手)", [
    { key: "volume", title: "VOL: ", type: "bar", baseValue: 0, styles: volumeBarStyles },
  ], (data) => ({ volume: data.volume, open: data.open, close: data.close })));
  registerIndicator(template("BACKEND_MACD", "MACD(12,26,9)", [
    { key: "macd", title: "MACD: ", type: "bar", baseValue: 0, styles: macdBarStyles },
    { key: "dif", title: "DIF: ", type: "line" },
    { key: "dea", title: "DEA: ", type: "line" },
  ], (data) => ({ macd: data.macd, dif: data.dif, dea: data.dea, open: 0, close: data.macd })));
  registerIndicator(template("BACKEND_KDJ", "KDJ(9,3,3)", ["k", "d", "j"].map((key) => ({
    key, title: `${key.toUpperCase()}: `, type: "line",
  })), (data) => ({ k: data.k, d: data.d, j: data.j })));
  registerIndicator(template("BACKEND_RSI", "RSI(14)", [
    { key: "rsi", title: "RSI: ", type: "line" },
  ], (data) => ({ rsi: data.rsi })));
  registerOverlay({
    name: CHIP_DISTRIBUTION,
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ overlay, bounding, yAxis }) => (
      buildChipDistributionFigures(overlay.extendData, bounding, yAxis)
    ),
  });
  registerOverlay({
    name: TRADE_MARKER,
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, overlay }) => {
      const coordinate = coordinates[0];
      const isBuy = overlay.extendData.action === "buy";
      if (overlay.extendData.action === "t") {
        const y = coordinate.y - 20;
        return [
          {
            type: "rect",
            ignoreEvent: true,
            attrs: { x: coordinate.x - 18, y: y - 10, width: 36, height: 20 },
            styles: { style: "fill", color: "#a16207" },
          },
          {
            type: "text",
            ignoreEvent: true,
            attrs: {
              x: coordinate.x,
              y,
              text: overlay.extendData.tKind === "positive" ? "正T" : "反T",
              align: "center",
              baseline: "middle",
            },
            styles: { color: "#ffffff", size: 12, weight: "bold" },
          },
        ];
      }
      const color = isBuy ? UP : DOWN;
      const y = coordinate.y + (isBuy ? 16 : -16);
      return [
        {
          type: "circle",
          ignoreEvent: true,
          attrs: { x: coordinate.x, y, r: 10 },
          styles: { style: "fill", color },
        },
        {
          type: "text",
          ignoreEvent: true,
          attrs: {
            x: coordinate.x,
            y,
            text: isBuy ? "B" : "S",
            align: "center",
            baseline: "middle",
          },
          styles: { color: "#ffffff", size: 12, weight: "bold" },
        },
      ];
    },
  });
  registerOverlay({
    name: TRAINING_BOUNDARY,
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const x = coordinates[0].x;
      const color = overlay.extendData.kind === "start" ? "#1677ff" : "#722ed1";
      return [
        {
          type: "line",
          ignoreEvent: true,
          attrs: { coordinates: [{ x, y: 0 }, { x, y: bounding.height }] },
          styles: { color, style: "dashed", dashedValue: [5, 4], size: 1.2 },
        },
        {
          type: "text",
          ignoreEvent: true,
          attrs: { x: x + 5, y: 12, text: overlay.extendData.label, align: "left", baseline: "top" },
          styles: { color, size: 12, backgroundColor: "transparent" },
        },
      ];
    },
  });
  registered = true;
}

const PANES = [
  { key: "volume", label: "VOL", indicator: "BACKEND_VOL" },
  { key: "macd", label: "MACD", indicator: "BACKEND_MACD" },
  { key: "kdj", label: "KDJ", indicator: "BACKEND_KDJ" },
  { key: "rsi", label: "RSI", indicator: "BACKEND_RSI" },
];

function formatSigned(value, suffix = "") {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--";
  const number = Number(value);
  return `${number > 0 ? "+" : ""}${number.toFixed(2)}${suffix}`;
}

export function buildCandleTooltip({ current, latestClose }) {
  const changeColor = Number(current.pct_change) > 0 ? UP : Number(current.pct_change) < 0 ? DOWN : "#999";
  const rows = [
    { title: "time", value: "{time}" },
    { title: "open", value: "{open}" },
    { title: "high", value: "{high}" },
    { title: "low", value: "{low}" },
    { title: "close", value: "{close}" },
    { title: "volume", value: "{volume}" },
    { title: "涨跌额", value: { text: formatSigned(current.change), color: changeColor } },
    { title: "涨跌幅", value: { text: formatSigned(current.pct_change, "%"), color: changeColor } },
  ];
  if (latestClose !== undefined) {
    const hasLatestClose = latestClose !== null && latestClose !== ""
      && Number.isFinite(Number(latestClose));
    const sincePct = Number(current.close) > 0 && hasLatestClose
      ? (Number(latestClose) / Number(current.close) - 1) * 100
      : null;
    rows.push({
      title: "至今涨跌幅",
      value: {
        text: sincePct === null ? "--" : formatSigned(sincePct, "%"),
        color: sincePct > 0 ? UP : sincePct < 0 ? DOWN : "#999",
      },
    });
  }
  return rows;
}

function indicatorBarColor(indicator, defaultStyles, key) {
  return indicator.styles?.bars?.[0]?.[key] ?? defaultStyles.bars[0][key];
}

export function volumeBarStyles(data, indicator, defaultStyles) {
  const kline = data.current.kLineData;
  let key = "noChangeColor";
  if (kline && kline.close > kline.open) key = "upColor";
  if (kline && kline.close < kline.open) key = "downColor";
  return { color: indicatorBarColor(indicator, defaultStyles, key) };
}

export function macdBarStyles(data, indicator, defaultStyles) {
  const current = data.current.indicatorData?.macd;
  const previous = data.prev?.indicatorData?.macd ?? Number.MIN_SAFE_INTEGER;
  const key = current > 0 ? "upColor" : current < 0 ? "downColor" : "noChangeColor";
  const color = indicatorBarColor(indicator, defaultStyles, key);
  return { style: previous < current ? "stroke" : "fill", color, borderColor: color };
}

export function toSequentialChartData(bar) {
  return { ...bar, timestamp: bar.seq };
}

export function formatSequenceTime(timestamp) {
  return `第 ${timestamp} 根`;
}

export function createTimeFormatter(formatTime) {
  return (dateTimeFormat, timestamp, format, type) => {
    if (formatTime) return formatTime(timestamp, type);
    const date = {};
    dateTimeFormat.formatToParts(new Date(timestamp)).forEach((part) => {
      const keys = {
        year: "YYYY", month: "MM", day: "DD", hour: "HH", minute: "mm", second: "ss",
      };
      const key = keys[part.type];
      if (key) date[key] = part.type === "hour" && part.value === "24" ? "00" : part.value;
    });
    return format.replace(/YYYY|MM|DD|HH|mm|ss/g, (key) => date[key]);
  };
}

export function buildTradeOverlays(markers = EMPTY_MARKERS, bars = []) {
  const hasMinuteCursor = bars.some((bar) => Number.isInteger(bar.minute_cursor));
  const hasDayRanges = bars.some((bar) => Number.isInteger(bar.training_day_start));
  const hasTrainingIndex = bars.some((bar) => Number.isInteger(bar.training_index));
  const hasSequence = bars.some((bar) => Number.isFinite(Number(bar.seq)));
  const overlays = markers.flatMap((marker) => {
    if (marker.action !== "buy" && marker.action !== "sell") return [];
    const revealedIndex = Number(marker.revealed_index);
    const executionIndex = Number(marker.execution_index ?? marker.revealed_index);
    const executionMinute = Number(marker.execution_minute_cursor);
    const markerIndex = marker.price_source === "close" ? executionIndex : revealedIndex;
    if (!Number.isInteger(markerIndex) || markerIndex < 0) return [];
    const dataIndex = hasMinuteCursor && Number.isInteger(executionMinute)
      ? bars.findIndex((bar) => Number.isInteger(bar.minute_cursor) && bar.minute_cursor >= executionMinute)
      : hasDayRanges
      ? bars.findIndex((bar) => (
        Number.isInteger(bar.training_day_start)
        && bar.training_day_start <= executionIndex
        && bar.training_day_end >= executionIndex
      ))
      : hasTrainingIndex
        ? bars.findIndex((bar) => bar.training_index === markerIndex)
        : hasSequence
          ? bars.findIndex((bar) => Number(bar.seq) === markerIndex + 1)
          : markerIndex;
    if (dataIndex < 0 || dataIndex >= bars.length) return [];
    const bar = bars[dataIndex];
    const hasPrice = marker.price !== null && marker.price !== undefined && Number.isFinite(Number(marker.price));
    const value = hasPrice ? Number(marker.price) : marker.action === "buy" ? bar.low : bar.high;
    return [{
      name: TRADE_MARKER,
      groupId: TRADE_MARKER_GROUP,
      lock: true,
      points: [{ dataIndex, value }],
      extendData: { action: marker.action, ...(marker.forced ? { forced: true } : {}) },
    }];
  });
  const byBar = new Map();
  overlays.forEach((overlay) => {
    const dataIndex = overlay.points[0].dataIndex;
    byBar.set(dataIndex, [...(byBar.get(dataIndex) ?? []), overlay]);
  });
  return [...byBar.values()].flatMap((group) => {
    const active = group.filter((overlay) => !overlay.extendData.forced);
    const forced = group.filter((overlay) => overlay.extendData.forced);
    const actions = active.map((overlay) => overlay.extendData.action);
    if (!actions.includes("buy") || !actions.includes("sell")) return group;
    const first = active[0];
    return [{
      ...first,
      points: [{
        dataIndex: first.points[0].dataIndex,
        value: Math.max(...active.map((overlay) => overlay.points[0].value)),
      }],
      extendData: {
        action: "t",
        tKind: first.extendData.action === "buy" ? "positive" : "reverse",
        actions,
      },
    }, ...forced];
  });
}

export function buildTrainingBoundaryOverlays(bars = [], currentIndex, status, initialVisibleBars = 60) {
  const boundaries = [{ index: Math.max(0, initialVisibleBars - 1), kind: "start", label: "模拟开始" }];
  if (status === "finished" && Number.isInteger(currentIndex)) {
    boundaries.push({ index: currentIndex, kind: "end", label: "模拟结束" });
  }
  const hasDayRanges = bars.some((bar) => Number.isInteger(bar.training_day_start));
  return boundaries.flatMap((boundary) => {
    const dataIndex = bars.findIndex((bar) => hasDayRanges
      ? Number.isInteger(bar.training_day_start)
        && bar.training_day_start <= boundary.index
        && bar.training_day_end >= boundary.index
      : bar.training_index === boundary.index);
    if (dataIndex < 0) return [];
    return [{
      name: TRAINING_BOUNDARY,
      groupId: TRAINING_BOUNDARY_GROUP,
      lock: true,
      points: [{ dataIndex, value: bars[dataIndex].close }],
      extendData: { kind: boundary.kind, label: boundary.label },
    }];
  });
}

export default function KLineChartView({
  bars = [], indicators = {}, loading = false, error = null,
  collapsed = {}, onCollapsedChange, dataVersion, increment = null,
  formatTime, formatTooltip, markers = EMPTY_MARKERS, toolbar = null,
  loadData = null, training = null, latestClose, onCrosshairChange, chipDistribution = null,
}) {
  const rootRef = useRef(null);
  const chartRef = useRef(null);
  const formatTimeRef = useRef(formatTime);
  const formatTooltipRef = useRef(formatTooltip);
  const loadDataRef = useRef(loadData);
  const latestCloseRef = useRef(latestClose);
  const crosshairChangeRef = useRef(onCrosshairChange);
  formatTimeRef.current = formatTime;
  formatTooltipRef.current = formatTooltip;
  loadDataRef.current = loadData;
  latestCloseRef.current = latestClose;
  crosshairChangeRef.current = onCrosshairChange;

  const visiblePanes = PANES.filter((pane) => indicators?.[pane.key]);
  // 调用方常传内联对象字面量，引用每次渲染都变；按序列化值比较，避免指标被反复重建。
  const indicatorsKey = JSON.stringify(indicators || {});
  const collapsedKey = JSON.stringify(collapsed || {});
  const expandedCount = visiblePanes.filter((pane) => !collapsed[pane.key]).length;
  const height = 390 + visiblePanes.length * 34 + expandedCount * 126;
  const showChart = loading || bars.length > 0;

  useEffect(() => {
    const root = rootRef.current;
    if (!root) return undefined;
    registerBackendIndicators();
    const chart = init(root, {
      locale: "zh-CN",
      timezone: "Asia/Shanghai",
      customApi: {
        formatDate: (...args) => createTimeFormatter(formatTimeRef.current)(...args),
      },
    });
    chartRef.current = chart;
    chart.setZoomEnabled(true);
    chart.setScrollEnabled(true);
    chart.setLoadDataCallback(({ type, data, callback }) => {
      if (type === "init") {
        callback([], false);
        return;
      }
      const direction = type === "forward" ? "before" : "after";
      const loader = loadDataRef.current;
      // klinecharts 9.8 回传的 data 是边界那根 K 线本身（含 date/datetime），
      // 不是 { cursor }；早期按 cursor 判断导致分页永远拿到空页。
      if (!loader || !data) {
        callback([], false);
        return;
      }
      Promise.resolve(loader({ direction, cursor: data.cursor, boundary: data }))
        .then((page) => callback(
          page?.bars || [],
          Boolean(direction === "before" ? page?.has_more_before : page?.has_more_after),
        ))
        .catch(() => callback([], true));
    });
    const handleCrosshairChange = (data) => crosshairChangeRef.current?.(data);
    chart.subscribeAction("onCrosshairChange", handleCrosshairChange);
    chart.setStyles({
      candle: {
        bar: {
          upColor: UP, downColor: DOWN, noChangeColor: "#999",
          upBorderColor: UP, downBorderColor: DOWN, noChangeBorderColor: "#999",
          upWickColor: UP, downWickColor: DOWN, noChangeWickColor: "#999",
        },
        tooltip: {
          custom: (...args) => (formatTooltipRef.current
            ? formatTooltipRef.current(...args)
            : buildCandleTooltip({ ...args[0], latestClose: latestCloseRef.current })),
        },
      },
      indicator: {
        bars: [{ upColor: UP, downColor: DOWN, noChangeColor: "#999" }],
        lines: COLORS.map((color) => ({ color, size: 1.2 })),
      },
    });
    chart.setPaneOptions({ id: "candle_pane", height: 340, minHeight: 220 });
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(root);
    return () => {
      observer.disconnect();
      chart.unsubscribeAction("onCrosshairChange", handleCrosshairChange);
      dispose(root);
      chartRef.current = null;
    };
  }, [showChart]);

  useEffect(() => {
    if (chartRef.current && dataVersion !== undefined) {
      chartRef.current.applyNewData(bars);
    }
  }, [dataVersion]);

  useEffect(() => {
    if (chartRef.current && dataVersion === undefined) {
      chartRef.current.applyNewData(bars);
    }
  }, [bars, dataVersion]);

  useEffect(() => {
    if (chartRef.current && increment) {
      chartRef.current.updateData(increment);
    }
  }, [increment]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    // 只移除本组件创建的指标：removeIndicator(paneId) 不传 name 会清空整个窗格，
    // 连内置蜡烛主图一起删掉，之后 createIndicator 是异步的，重建追不上就成空白主图。
    chart.removeIndicator("candle_pane", "BACKEND_MA");
    chart.removeIndicator("candle_pane", "BACKEND_BOLL");
    if (indicators?.ma) chart.createIndicator("BACKEND_MA", false, { id: "candle_pane" });
    if (indicators?.boll) chart.createIndicator("BACKEND_BOLL", true, { id: "candle_pane" });
    for (const pane of PANES) {
      chart.removeIndicator(pane.key);
      if (indicators?.[pane.key]) {
        chart.createIndicator(pane.indicator, false, {
          id: pane.key, height: collapsed[pane.key] ? 30 : 150,
          state: collapsed[pane.key] ? "minimize" : "normal",
        });
      }
    }
  }, [indicatorsKey, collapsedKey, dataVersion]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.removeOverlay({ groupId: CHIP_DISTRIBUTION_GROUP });
    if (chipDistribution?.points?.length) {
      chart.createOverlay({
        name: CHIP_DISTRIBUTION,
        groupId: CHIP_DISTRIBUTION_GROUP,
        lock: true,
        points: [{ value: chipDistribution.latest_close ?? chipDistribution.points[0].price }],
        extendData: chipDistribution,
      }, "candle_pane");
    }
  }, [chipDistribution, dataVersion]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.removeOverlay({ groupId: TRADE_MARKER_GROUP });
    chart.removeOverlay({ groupId: TRAINING_BOUNDARY_GROUP });
    const overlays = buildTradeOverlays(markers, bars);
    if (overlays.length) chart.createOverlay(overlays, "candle_pane");
    if (training) {
      const boundaries = buildTrainingBoundaryOverlays(
        bars, training.currentIndex, training.status, training.initialVisibleBars,
      );
      if (boundaries.length) chart.createOverlay(boundaries, "candle_pane");
    }
  }, [markers, bars, dataVersion, increment, training]);

  const handleZoom = (scale) => {
    const chart = chartRef.current;
    if (chart && bars.length) chart.zoomAtDataIndex(scale, bars.length - 1, 100);
  };
  const resetZoom = () => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.setBarSpace(8);
    chart.scrollToRealTime(100);
  };

  return (
    <div>
      <Space wrap style={{ marginBottom: 8 }}>
        {toolbar}
        <Button size="small" disabled={!bars.length} onClick={() => handleZoom(1.25)}>放大</Button>
        <Button size="small" disabled={!bars.length} onClick={() => handleZoom(0.8)}>缩小</Button>
        <Button size="small" disabled={!bars.length} onClick={resetZoom}>重置缩放</Button>
        {visiblePanes.map((pane) => (
          <Button
            key={pane.key} size="small"
            onClick={() => onCollapsedChange?.({ ...collapsed, [pane.key]: !collapsed[pane.key] })}
          >
            {collapsed[pane.key] ? `展开 ${pane.label}` : `折叠 ${pane.label}`}
          </Button>
        ))}
      </Space>
      {error ? <Alert type="error" showIcon message={`K 线加载失败：${error}`} /> : null}
      {!loading && !bars.length && !error ? (
        <Empty description="当前周期暂无 K 线数据，请先补数或调整日期范围" />
      ) : null}
      {showChart ? (
        <div ref={rootRef} style={{ width: "100%", height, opacity: loading ? 0.45 : 1 }} />
      ) : null}
    </div>
  );
}
