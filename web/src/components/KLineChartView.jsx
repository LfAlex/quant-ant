import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Alert, Button, Dropdown, Empty, Space, Tag } from "antd";
import { EditOutlined } from "@ant-design/icons";
import {
  dispose, init, registerIndicator, registerOverlay,
} from "klinecharts";
import { DEFAULT_MA_WINDOWS, normalizeMaWindows } from "../maWindows.js";

const UP = "#d9363e";
const DOWN = "#159a75";
const COLORS = ["#f5222d", "#fa8c16", "#1677ff", "#722ed1", "#13c2c2", "#eb2f96"];

const TRADE_MARKER = "CONTROLLED_TRADE_MARKER";
const TRADE_MARKER_GROUP = "controlled-trade-markers";
const EXIT_REASON_TEXT = {
  stop_loss: "止损",
  take_profit: "止盈",
  max_holding: "到期",
  rebalance: "调仓",
};
const ENTRY_REASON_TEXT = {
  signal: "策略买入",
  rebalance: "调仓买入",
};
const TRAINING_BOUNDARY = "TRAINING_BOUNDARY";
const TRAINING_BOUNDARY_GROUP = "training-boundaries";
const POSITION_COST_LINE = "POSITION_COST_LINE";
const POSITION_COST_SEGMENT = "POSITION_COST_SEGMENT";
const POSITION_COST_GROUP = "position-cost-line";
const EMPTY_MARKERS = [];
let registered = false;
const registeredMaNames = new Set();

// 默认周期沿用旧指标名，自定义周期按天数生成独立名称，避免覆盖 klinecharts 已注册定义。
export function maIndicatorName(windows) {
  return windows.join(",") === DEFAULT_MA_WINDOWS.join(",")
    ? "BACKEND_MA"
    : `BACKEND_MA_${windows.join("_")}`;
}

function registerMaIndicator(windows) {
  const name = maIndicatorName(windows);
  if (registeredMaNames.has(name)) return name;
  registerIndicator({
    name,
    shortName: "MA",
    figures: windows.map((window) => ({
      key: `ma${window}`, title: `MA${window}: `, type: "line",
    })),
    calc: (dataList) => dataList.map((data) => Object.fromEntries(
      windows.map((window) => [`ma${window}`, data[`ma${window}`]]),
    )),
  });
  registeredMaNames.add(name);
  return name;
}

// 筹码绘制在图表右侧的独立列里（按主图价格轴对齐 y），K 线窗格本身不再预留留白，
// 缩放、左右拖动都不受筹码影响。
export function buildChipDistributionFigures(payload, bounding, yAxis) {
  const points = (payload?.points || []).filter((item) => (
    Number.isFinite(Number(item.price)) && Number(item.weight_pct) > 0
  ));
  if (!points.length || !yAxis) return [];
  const maxWeight = Math.max(...points.map((item) => Number(item.weight_pct)));
  const top = Number.isFinite(bounding.top) ? bounding.top : 0;
  const bottom = top + bounding.height;
  const maxWidth = Math.max(4, bounding.width - 2);
  const height = Math.max(2, Math.min(6, bounding.height / 80));
  return points.flatMap((item) => {
    const priceY = yAxis.convertToPixel(Number(item.price));
    if (!Number.isFinite(priceY) || priceY < top || priceY > bottom) return [];
    const width = Math.max(1, Number(item.weight_pct) / maxWeight * maxWidth);
    return [{
      type: "rect",
      ignoreEvent: true,
      attrs: {
        x: 0,
        y: Math.max(top, Math.min(bottom - height, priceY - height / 2)),
        width,
        height,
      },
      styles: { style: "fill", color: "rgba(91, 143, 249, 0.72)" },
    }];
  });
}

// 筹码列的宽度随图表宽度变化，最多 180px、最少 96px。
export function chipColumnWidth(containerWidth) {
  const width = Number.isFinite(containerWidth) && containerWidth > 0 ? containerWidth : 600;
  return Math.round(Math.min(180, Math.max(96, width * 0.18)));
}

function registerBackendIndicators() {
  if (registered) return;
  // 金额类指标统一 2 位小数：默认 4 位会让坐标轴与图例数字又长又挤，
  // 和小图的提示文字/线头标签叠在一起。
  const template = (name, shortName, figures, calc, precision) => ({
    name, shortName, figures, precision, calc: (dataList) => dataList.map(calc),
  });
  registerIndicator(template("BACKEND_MA", "MA", DEFAULT_MA_WINDOWS.map((window) => ({
    key: `ma${window}`, title: `MA${window}: `, type: "line",
  })), (data) => Object.fromEntries(DEFAULT_MA_WINDOWS.map((window) => [`ma${window}`, data[`ma${window}`]]))));
  registeredMaNames.add("BACKEND_MA");
  registerIndicator(template("BACKEND_BOLL", "BOLL(20,2)", ["mid", "upper", "lower"].map((key) => ({
    key: `boll_${key}`, title: `${key.toUpperCase()}: `, type: "line",
  })), (data) => ({
    boll_mid: data.boll_mid, boll_upper: data.boll_upper, boll_lower: data.boll_lower,
  })));
  registerIndicator(template("BACKEND_AMOUNT", "成交额(亿)", [
    { key: "amount", title: "成交额: ", type: "bar", baseValue: 0, styles: volumeBarStyles },
  ], (data) => ({
    amount: amountInYi(data.amount) ?? 0, open: data.open, close: data.close,
  }), 2));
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
  // 后端 turnover_rate 是小数口径（0.0156 = 1.56%），副图统一按百分比展示
  registerIndicator(template("BACKEND_TURNOVER", "换手率(%)", [
    { key: "turnover", title: "换手率: ", type: "bar", baseValue: 0, styles: volumeBarStyles },
  ], (data) => ({
    turnover: data.turnover_rate === null || data.turnover_rate === undefined
      || !Number.isFinite(Number(data.turnover_rate))
      ? 0
      : Number(data.turnover_rate) * 100,
    open: data.open, close: data.close,
  }), 2));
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
            styles: { color: "#ffffff", size: 12, weight: "bold", backgroundColor: "transparent" },
          },
        ];
      }
      const color = isBuy ? UP : DOWN;
      const y = coordinate.y + (isBuy ? 16 : -16);
      const figures = [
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
          styles: { color: "#ffffff", size: 12, weight: "bold", backgroundColor: "transparent" },
        },
      ];
      const exitLabel = isBuy ? null : EXIT_REASON_TEXT[overlay.extendData.exitReason];
      if (exitLabel) {
        figures.push({
          type: "text",
          ignoreEvent: true,
          attrs: {
            x: coordinate.x + 13,
            y,
            text: exitLabel,
            align: "left",
            baseline: "middle",
          },
          styles: { color: DOWN, size: 11, backgroundColor: "#edfff7" },
        });
      }
      const entryText = isBuy ? ENTRY_REASON_TEXT[overlay.extendData.entryReason] : null;
      const entryDetail = overlay.extendData.entryDetail;
      const entryLabel = entryText
        ? entryDetail
          ? `${entryText}·${entryDetail}`
          : entryText
        : null;
      if (entryLabel) {
        figures.push({
          type: "text",
          ignoreEvent: true,
          attrs: {
            x: coordinate.x + 13,
            y,
            text: entryLabel,
            align: "left",
            baseline: "middle",
          },
          styles: { color: UP, size: 11, backgroundColor: "#fff1f0" },
        });
      }
      return figures;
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
  registerOverlay({
    name: POSITION_COST_SEGMENT,
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const [start, end] = coordinates;
      if (!Number.isFinite(start?.y) || !Number.isFinite(end?.x)) return [];
      const color = "#a16207";
      const y = start.y;
      return [
        {
          type: "line",
          ignoreEvent: true,
          attrs: { coordinates: [{ x: start.x, y }, { x: end.x, y }] },
          styles: { color, style: "dashed", dashedValue: [6, 4], size: 1.2 },
        },
        {
          type: "text",
          ignoreEvent: true,
          attrs: {
            x: Math.min(end.x + 5, Math.max(0, bounding.width - 4)),
            y: y - 6,
            text: overlay.extendData.label,
            align: "left",
            baseline: "bottom",
          },
          styles: { color, size: 12, backgroundColor: "#fffbeb" },
        },
      ];
    },
  });
  registerOverlay({
    name: POSITION_COST_LINE,
    totalStep: 1,
    needDefaultPointFigure: false,
    needDefaultXAxisFigure: false,
    needDefaultYAxisFigure: false,
    createPointFigures: ({ coordinates, bounding, overlay }) => {
      const y = coordinates[0]?.y;
      if (!Number.isFinite(y)) return [];
      const color = "#a16207";
      return [
        {
          type: "line",
          ignoreEvent: true,
          attrs: { coordinates: [{ x: 0, y }, { x: bounding.width, y }] },
          styles: { color, style: "dashed", dashedValue: [6, 4], size: 1.2 },
        },
        {
          type: "text",
          ignoreEvent: true,
          attrs: {
            x: Math.max(0, bounding.width - 4),
            y: y - 6,
            text: overlay.extendData.label,
            align: "right",
            baseline: "bottom",
          },
          styles: { color, size: 12, backgroundColor: "#fffbeb" },
        },
      ];
    },
  });
  registered = true;
}

export function buildPositionCostOverlay(cost) {
  const value = Number(cost);
  if (!Number.isFinite(value) || value <= 0) return null;
  return {
    name: POSITION_COST_LINE,
    groupId: POSITION_COST_GROUP,
    lock: true,
    points: [{ dataIndex: 0, value }],
    extendData: { label: `持仓成本 ${value.toFixed(2)}` },
  };
}

const PANES = [
  { key: "volume", label: "成交额", indicator: "BACKEND_AMOUNT" },
  { key: "macd", label: "MACD", indicator: "BACKEND_MACD" },
  { key: "kdj", label: "KDJ", indicator: "BACKEND_KDJ" },
  { key: "rsi", label: "RSI", indicator: "BACKEND_RSI" },
  { key: "turnover", label: "换手率", indicator: "BACKEND_TURNOVER" },
];

// klinecharts 9.8 内置可画覆盖层模板，按研究习惯分组；points 为落点数。
export const DRAWING_TOOL_GROUPS = [
  {
    label: "趋势 / 线段",
    tools: [
      { name: "straightLine", label: "趋势线", points: 2 },
      { name: "segment", label: "线段", points: 2 },
      { name: "rayLine", label: "射线", points: 2 },
    ],
  },
  {
    label: "水平 / 垂直线",
    tools: [
      { name: "horizontalStraightLine", label: "水平线", points: 1 },
      { name: "horizontalSegment", label: "水平线段", points: 2 },
      { name: "horizontalRayLine", label: "水平射线", points: 2 },
      { name: "verticalStraightLine", label: "垂直线", points: 1 },
      { name: "verticalSegment", label: "垂直线段", points: 2 },
      { name: "verticalRayLine", label: "垂直射线", points: 2 },
    ],
  },
  {
    label: "通道 / 价格",
    tools: [
      { name: "parallelStraightLine", label: "平行通道", points: 3 },
      { name: "priceChannelLine", label: "价格通道", points: 3 },
      { name: "priceLine", label: "价格线", points: 1 },
    ],
  },
  {
    label: "斐波那契",
    tools: [
      { name: "fibonacciLine", label: "斐波那契回调（黄金分割）", points: 2 },
    ],
  },
  {
    label: "标注",
    tools: [
      { name: "simpleAnnotation", label: "箭头标注", points: 1 },
      { name: "simpleTag", label: "价格标签", points: 1 },
    ],
  },
];

const DRAWING_TOOL_BY_NAME = new Map(
  DRAWING_TOOL_GROUPS.flatMap((group) => group.tools.map((tool) => [tool.name, tool])),
);

function formatSigned(value, suffix = "") {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--";
  const number = Number(value);
  return `${number > 0 ? "+" : ""}${number.toFixed(2)}${suffix}`;
}

/** 服务端 amount 单位是元；成交量单位随周期变化（手/股），统一换算成亿元展示。 */
export function amountInYi(value) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) return null;
  return Number(value) / 1e8;
}

export function formatAmountYi(value) {
  const yi = amountInYi(value);
  if (yi === null) return "--";
  return `${yi.toLocaleString("zh-CN", {
    minimumFractionDigits: 2, maximumFractionDigits: 2,
  })}亿`;
}

function formatTurnover(value) {
  if (value === null || value === undefined || value === "" || !Number.isFinite(Number(value))) {
    return "--";
  }
  return `${(Number(value) * 100).toFixed(2)}%`;
}

export function buildCandleTooltip({ current, prev, latestClose }) {
  const bar = current ?? {};
  const previous = prev ?? {};
  const close = Number(bar.close ?? bar.kLineData?.close);
  const prevClose = Number(previous.close ?? previous.kLineData?.close);
  const hasPrevClose = Number.isFinite(close) && Number.isFinite(prevClose) && prevClose > 0;
  // 实时/训练等来源的 bar 可能没有后端算好的 change 字段，用前一根收盘价兜底。
  const change = bar.change ?? (hasPrevClose ? close - prevClose : null);
  const pctChange = bar.pct_change ?? (hasPrevClose ? (close / prevClose - 1) * 100 : null);
  const changeColor = Number(pctChange) > 0 ? UP : Number(pctChange) < 0 ? DOWN : "#999";
  const amount = bar.amount ?? bar.kLineData?.amount;
  const rows = [
    { title: "time", value: "{time}" },
    { title: "open", value: "{open}" },
    { title: "high", value: "{high}" },
    { title: "low", value: "{low}" },
    { title: "close", value: "{close}" },
    { title: "成交额", value: formatAmountYi(amount) },
    { title: "涨跌额", value: { text: formatSigned(change), color: changeColor } },
    { title: "涨跌幅", value: { text: formatSigned(pctChange, "%"), color: changeColor } },
    { title: "换手率", value: formatTurnover(bar.turnover_rate) },
  ];
  if (latestClose !== undefined) {
    const hasLatestClose = latestClose !== null && latestClose !== ""
      && Number.isFinite(Number(latestClose));
    const sincePct = close > 0 && hasLatestClose
      ? (Number(latestClose) / close - 1) * 100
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

function barIndexFlags(bars) {
  return {
    hasMinuteCursor: bars.some((bar) => Number.isInteger(bar.minute_cursor)),
    hasDayRanges: bars.some((bar) => Number.isInteger(bar.training_day_start)),
    hasTrainingIndex: bars.some((bar) => Number.isInteger(bar.training_index)),
    hasSequence: bars.some((bar) => Number.isFinite(Number(bar.seq))),
  };
}

function resolveBarIndex({ markerIndex, executionIndex, executionMinute }, bars, flags) {
  if (flags.hasMinuteCursor && Number.isInteger(executionMinute)) {
    return bars.findIndex(
      (bar) => Number.isInteger(bar.minute_cursor) && bar.minute_cursor >= executionMinute,
    );
  }
  if (flags.hasDayRanges) {
    return bars.findIndex((bar) => (
      Number.isInteger(bar.training_day_start)
      && bar.training_day_start <= executionIndex
      && bar.training_day_end >= executionIndex
    ));
  }
  if (flags.hasTrainingIndex) {
    return bars.findIndex((bar) => bar.training_index === markerIndex);
  }
  if (flags.hasSequence) {
    return bars.findIndex((bar) => Number(bar.seq) === markerIndex + 1);
  }
  return markerIndex;
}

function markerBarIndex(marker, bars, flags) {
  const revealedIndex = Number(marker.revealed_index);
  const executionIndex = Number(marker.execution_index ?? marker.revealed_index);
  const executionMinute = Number(marker.execution_minute_cursor);
  const markerIndex = marker.price_source === "close" ? executionIndex : revealedIndex;
  if (!Number.isInteger(markerIndex) || markerIndex < 0) return -1;
  return resolveBarIndex({ markerIndex, executionIndex, executionMinute }, bars, flags);
}

export function buildTradeOverlays(markers = EMPTY_MARKERS, bars = []) {
  const flags = barIndexFlags(bars);
  const overlays = markers.flatMap((marker) => {
    if (marker.action !== "buy" && marker.action !== "sell") return [];
    const dataIndex = markerBarIndex(marker, bars, flags);
    if (dataIndex < 0 || dataIndex >= bars.length) return [];
    const bar = bars[dataIndex];
    const hasPrice = marker.price !== null && marker.price !== undefined && Number.isFinite(Number(marker.price));
    const value = hasPrice ? Number(marker.price) : marker.action === "buy" ? bar.low : bar.high;
    return [{
      name: TRADE_MARKER,
      groupId: TRADE_MARKER_GROUP,
      lock: true,
      points: [{ dataIndex, value }],
      extendData: {
        action: marker.action,
        ...(marker.exitReason ? { exitReason: marker.exitReason } : {}),
        ...(marker.entryReason ? { entryReason: marker.entryReason } : {}),
        ...(marker.entryDetail ? { entryDetail: marker.entryDetail } : {}),
        ...(marker.forced ? { forced: true } : {}),
      },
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

// 分页会在左侧补入历史 K 线，重置时按时间重新定位成交，避免沿用旧下标。
function fitTrades(chart, range) {
  if (!range) return false;
  const data = chart.getDataList();
  const first = data.findIndex((bar) => bar.timestamp === range.first);
  const last = data.findIndex((bar) => bar.timestamp === range.last);
  const width = chart.getSize("candle_pane", "main")?.width;
  if (first < 0 || last < first || !width) return false;
  const span = last - first + 1;
  const space = Math.max(1, Math.min(12, width / (span + 16)));
  chart.setBarSpace(space);
  const padding = Math.floor((width / space - span) / 2);
  chart.scrollToDataIndex(Math.min(data.length - 1 + 5, last + Math.max(0, padding)), 0);
  return true;
}

function buyCostTotal(marker) {
  const price = Number(marker.price);
  const quantity = Number(marker.quantity);
  if (!Number.isFinite(price) || !Number.isFinite(quantity) || quantity <= 0) return null;
  const fees = marker.fees && typeof marker.fees === "object" ? marker.fees : {};
  const feeTotal = Number.isFinite(Number(fees.total))
    ? Number(fees.total)
    : Object.values(fees).reduce((sum, value) => (
      sum + (Number.isFinite(Number(value)) ? Number(value) : 0)
    ), 0);
  return { quantity, cost: price * quantity + feeTotal };
}

// 回放时持仓已强制平仓，account.avg_cost 归零；按成交流水还原每段持仓成本。
// 与训练账户口径一致：买入加总成本，卖出按卖出数量占持仓比例冲减成本，剩余持仓均价不变。
export function buildCostSegmentOverlays(markers = EMPTY_MARKERS, bars = []) {
  if (!bars.length) return [];
  const flags = barIndexFlags(bars);
  const segments = [];
  const pushSegment = (startIndex, endIndex, totalCost, quantity, isOpen = false) => {
    if (!Number.isFinite(totalCost) || totalCost <= 0 || quantity <= 0) return;
    const value = totalCost / quantity;
    segments.push({
      name: POSITION_COST_SEGMENT,
      groupId: POSITION_COST_GROUP,
      lock: true,
      points: [
        { dataIndex: startIndex, value },
        { dataIndex: Math.max(startIndex, endIndex), value },
      ],
      extendData: { label: `成本 ${value.toFixed(2)}`, ...(isOpen ? { open: true } : {}) },
    });
  };
  let open = null;
  markers.forEach((marker) => {
    if (marker.action !== "buy" && marker.action !== "sell") return;
    const dataIndex = markerBarIndex(marker, bars, flags);
    if (dataIndex < 0 || dataIndex >= bars.length) return;
    if (marker.action === "buy") {
      const lot = buyCostTotal(marker);
      if (!lot) return;
      if (open === null) {
        open = { startIndex: dataIndex, quantity: lot.quantity, cost: lot.cost };
      } else {
        open.quantity += lot.quantity;
        open.cost += lot.cost;
      }
      return;
    }
    if (open === null) return;
    const sold = Number(marker.quantity);
    const quantity = Number.isFinite(sold) && sold > 0
      ? Math.min(sold, open.quantity)
      : open.quantity;
    const basis = open.cost * (quantity / open.quantity);
    open.quantity -= quantity;
    open.cost -= basis;
    if (open.quantity <= 1e-6) {
      pushSegment(open.startIndex, dataIndex, open.cost + basis, quantity + open.quantity);
      open = null;
    }
  });
  if (open !== null) {
    pushSegment(open.startIndex, bars.length - 1, open.cost, open.quantity, true);
  }
  return segments;
}

// 把训练索引换算成图表数据下标：分钟 K 以所属交易日区间匹配，日/周/月按 training_index。
export function trainingBarDataIndex(bars = [], trainingIndex) {
  if (!Number.isInteger(trainingIndex)) return -1;
  const hasDayRanges = bars.some((bar) => Number.isInteger(bar.training_day_start));
  return bars.findIndex((bar) => (hasDayRanges
    ? Number.isInteger(bar.training_day_start)
      && bar.training_day_start <= trainingIndex
      && bar.training_day_end >= trainingIndex
    : bar.training_index === trainingIndex));
}

export function buildTrainingBoundaryOverlays(bars = [], currentIndex, status, initialVisibleBars = 60) {
  const boundaries = [{ index: Math.max(0, initialVisibleBars - 1), kind: "start", label: "模拟开始" }];
  if (status === "finished" && Number.isInteger(currentIndex)) {
    boundaries.push({ index: currentIndex, kind: "end", label: "模拟结束" });
  }
  return boundaries.flatMap((boundary) => {
    const dataIndex = trainingBarDataIndex(bars, boundary.index);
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
  maWindows = DEFAULT_MA_WINDOWS, fitTrainingRange = false, tradeRange = null,
  positionCost = null, showCostSegments = false, baseHeight = 390,
  enableDrawing = false, drawingScope = "", savedDrawings = null, savedDrawingsScope = null,
  onDrawingsChange = null, fillHeight = false, overlay = null,
}) {
  const rootRef = useRef(null);
  const chartRef = useRef(null);
  // 画线持久化：savedDrawings 只在 scope 匹配时恢复，避免把个股划线套到训练图上。
  const savedDrawingsRef = useRef([]);
  const savedDrawingsScopeRef = useRef(null);
  const drawingScopeRef = useRef(drawingScope);
  const restorePendingRef = useRef(false);
  const suppressPersistRef = useRef(false);
  const persistTimerRef = useRef(null);
  const onDrawingsChangeRef = useRef(onDrawingsChange);
  const tryRestoreRef = useRef(null);
  onDrawingsChangeRef.current = onDrawingsChange;
  savedDrawingsScopeRef.current = savedDrawingsScope;
  // 筹码列渲染状态（宽度 + 按主图价格轴换算后的条形），随缩放/滚动重算。
  const [chipColumn, setChipColumn] = useState(null);
  const chipPayloadRef = useRef(null);
  chipPayloadRef.current = chipDistribution;
  const formatTimeRef = useRef(formatTime);
  const formatTooltipRef = useRef(formatTooltip);
  const loadDataRef = useRef(loadData);
  const latestCloseRef = useRef(latestClose);
  const crosshairChangeRef = useRef(onCrosshairChange);
  // 全量载入后若需定位到「模拟开始」，等 onDataReady 再滚一次（applyNewData 是异步的）。
  const trainingRef = useRef(training);
  const fitPendingRef = useRef(false);
  const programmaticScrollRef = useRef(false);
  formatTimeRef.current = formatTime;
  formatTooltipRef.current = formatTooltip;
  loadDataRef.current = loadData;
  latestCloseRef.current = latestClose;
  crosshairChangeRef.current = onCrosshairChange;
  trainingRef.current = training;

  // 用主图价格轴把筹码价格换算成图表内的绝对 y，独立列按同一坐标绘制，
  // 缩放/滚动后重新对齐；K 线窗格本身不做任何留白限制。
  const syncChipColumn = useCallback(() => {
    const chart = chartRef.current;
    const root = rootRef.current;
    const payload = chipPayloadRef.current;
    if (!chart || !root || !payload?.points?.length) {
      setChipColumn(null);
      return;
    }
    const size = chart.getSize("candle_pane");
    if (!size) return;
    // 用外层容器宽度决定筹码列宽：用图表自身宽度会随列出现/消失反复变化。
    const width = chipColumnWidth(root.parentElement?.clientWidth || root.clientWidth);
    const figures = buildChipDistributionFigures(
      payload,
      { width, height: size.height, top: Number.isFinite(size.top) ? size.top : 0 },
      {
        convertToPixel: (price) => chart.convertToPixel(
          { value: price }, { paneId: "candle_pane", absolute: true },
        )?.y,
      },
    );
    setChipColumn({ width, figures });
  }, []);

  const visiblePanes = PANES.filter((pane) => indicators?.[pane.key]);
  // 调用方常传内联对象字面量，引用每次渲染都变；按序列化值比较，避免指标被反复重建。
  const indicatorsKey = JSON.stringify(indicators || {});
  const maWindowList = useMemo(() => normalizeMaWindows(maWindows), [maWindows]);
  const maKey = maWindowList.join(",");
  const collapsedKey = JSON.stringify(collapsed || {});
  // 训练 boundaries 由这三个标量决定，按值比较避免内联对象引用变化触发覆盖层重建。
  const trainingKey = training
    ? `${training.currentIndex}|${training.status}|${training.initialVisibleBars}`
    : "";
  const costKey = Number.isFinite(Number(positionCost)) && Number(positionCost) > 0
    ? Number(positionCost).toFixed(4)
    : "";
  const expandedCount = visiblePanes.filter((pane) => !collapsed[pane.key]).length;
  const height = baseHeight + visiblePanes.length * 34 + expandedCount * 126;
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
    // 只读回放：把「模拟开始」到「模拟结束」整段训练自适应铺进视窗，两个边界都要可见。
    // 首次载入会顺带触发自动分页（历史前插/训练后数据后补），每次就绪都重新适配，
    // 直到用户主动滚动或缩放才释放，避免追加页把视窗推走。
    const applyTrainingFit = () => {
      const current = chartRef.current;
      const t = trainingRef.current;
      if (!current || !t) return;
      const dataList = current.getDataList();
      const startIndex = trainingBarDataIndex(dataList, Math.max(0, (Number(t.initialVisibleBars) || 60) - 1));
      if (startIndex < 0) return;
      const endIndex = t.status === "finished" && Number.isInteger(t.currentIndex)
        ? trainingBarDataIndex(dataList, t.currentIndex)
        : -1;
      programmaticScrollRef.current = true;
      if (endIndex >= startIndex) {
        const span = endIndex - startIndex + 1;
        const padding = Math.max(2, Math.round(span * 0.06));
        const width = current.getSize("candle_pane", "main")?.width || 0;
        if (width > 0) {
          // 视窗宽度刚好容纳训练段 + 左右留白，barSpace 落在 [1,50] 内由库自身钳制。
          current.setBarSpace(Math.min(50, Math.max(1, width / (span + padding * 2))));
        }
        // 让训练段末端右侧留出 padding 根，配合上面的 barSpace 使起止边界居中可见。
        current.scrollToDataIndex(endIndex + padding, 0);
      } else {
        current.scrollToDataIndex(startIndex, 0);
      }
      programmaticScrollRef.current = false;
    };
    const handleDataReady = () => {
      if (fitPendingRef.current) applyTrainingFit();
      tryRestoreRef.current?.();
    };
    const releaseFitOnInteract = () => {
      // 定位本身触发的滚动不算用户交互
      if (programmaticScrollRef.current) return;
      fitPendingRef.current = false;
    };
    chart.setStyles({
      candle: {
        bar: {
          upColor: UP, downColor: DOWN, noChangeColor: "#999",
          upBorderColor: UP, downBorderColor: DOWN, noChangeBorderColor: "#999",
          upWickColor: UP, downWickColor: DOWN, noChangeWickColor: "#999",
        },
        priceMark: {
          // 最高/最低价会在 K 线线头画数字标签，常与左上角提示文字、指标图例重叠；
          // 高低价在 tooltip 中已有展示，这里不再重复标在图上。
          high: { show: false },
          low: { show: false },
        },
        tooltip: {
          custom: (...args) => (formatTooltipRef.current
            ? formatTooltipRef.current(...args)
            : buildCandleTooltip({ ...args[0], latestClose: latestCloseRef.current })),
        },
      },
      indicator: {
        bars: [{ upColor: UP, downColor: DOWN, noChangeColor: "#999" }],
        // dashedValue 不能省：klinecharts 合并相邻线段时会直接读 styles.dashedValue[0]，
        // 缺失会让指标绘制整帧抛错。
        lines: COLORS.map((color) => ({ color, size: 1.2, dashedValue: [] })),
      },
    });
    chart.setPaneOptions({ id: "candle_pane", height: 340, minHeight: 220 });
    // 缩放/滚动改变价格轴映射，重算筹码列的纵向位置；不再调整右侧留白，K 线可自由拖动。
    const handleViewportChange = () => syncChipColumn();
    chart.subscribeAction("onZoom", handleViewportChange);
    chart.subscribeAction("onScroll", handleViewportChange);
    chart.subscribeAction("onDataReady", handleDataReady);
    chart.subscribeAction("onZoom", releaseFitOnInteract);
    chart.subscribeAction("onScroll", releaseFitOnInteract);
    syncChipColumn();
    const observer = new ResizeObserver(() => {
      chart.resize();
      syncChipColumn();
    });
    observer.observe(root);
    return () => {
      observer.disconnect();
      chart.unsubscribeAction("onZoom", handleViewportChange);
      chart.unsubscribeAction("onScroll", handleViewportChange);
      chart.unsubscribeAction("onCrosshairChange", handleCrosshairChange);
      chart.unsubscribeAction("onDataReady", handleDataReady);
      chart.unsubscribeAction("onZoom", releaseFitOnInteract);
      chart.unsubscribeAction("onScroll", releaseFitOnInteract);
      dispose(root);
      chartRef.current = null;
      setChipColumn(null);
      if (persistTimerRef.current) {
        clearTimeout(persistTimerRef.current);
        persistTimerRef.current = null;
      }
      drawingIdsRef.current.clear();
      drawingHistoryRef.current = [];
      drawingProgressRef.current = null;
      // 图表重建后需要把已保存的划线重新画回去。
      restorePendingRef.current = Boolean(savedDrawingsRef.current?.length);
    };
  }, [showChart, syncChipColumn]);

  useEffect(() => {
    if (chartRef.current && dataVersion !== undefined) {
      chartRef.current.applyNewData(bars);
      fitPendingRef.current = Boolean(fitTrainingRange && training && bars.length);
    }
    syncChipColumn();
  }, [dataVersion, syncChipColumn]);

  useEffect(() => {
    if (chartRef.current && dataVersion === undefined) {
      chartRef.current.applyNewData(bars);
    }
    syncChipColumn();
  }, [bars, dataVersion, syncChipColumn]);

  useEffect(() => {
    // increment 支持单根或数组（训练一次操作可能揭示多根 K 线）。
    // 用 updateData 增量追加，避免 applyNewData 全量替换导致视口复位与卡顿。
    if (chartRef.current && increment) {
      const list = Array.isArray(increment) ? increment : [increment];
      list.forEach((bar) => chartRef.current.updateData(bar));
      syncChipColumn();
    }
  }, [increment, syncChipColumn]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    // 只移除本组件创建的指标：removeIndicator(paneId) 不传 name 会清空整个窗格，
    // 连内置蜡烛主图一起删掉，之后 createIndicator 是异步的，重建追不上就成空白主图。
    for (const name of registeredMaNames) chart.removeIndicator("candle_pane", name);
    chart.removeIndicator("candle_pane", "BACKEND_BOLL");
    if (indicators?.ma) {
      chart.createIndicator(registerMaIndicator(maWindowList), false, { id: "candle_pane" });
    }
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
  }, [indicatorsKey, collapsedKey, maKey]);

  useEffect(() => {
    syncChipColumn();
  }, [chipDistribution, dataVersion, syncChipColumn]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart) return;
    chart.removeOverlay({ groupId: TRADE_MARKER_GROUP });
    chart.removeOverlay({ groupId: TRAINING_BOUNDARY_GROUP });
    chart.removeOverlay({ groupId: POSITION_COST_GROUP });
    const overlays = buildTradeOverlays(markers, bars);
    if (overlays.length) chart.createOverlay(overlays, "candle_pane");
    if (training) {
      const boundaries = buildTrainingBoundaryOverlays(
        bars, training.currentIndex, training.status, training.initialVisibleBars,
      );
      if (boundaries.length) chart.createOverlay(boundaries, "candle_pane");
    }
    const costOverlay = buildPositionCostOverlay(positionCost);
    if (costOverlay) chart.createOverlay(costOverlay, "candle_pane");
    if (showCostSegments) {
      // 有持仓成本线时不再画未平仓成本段，避免同一价格两条线和标签重叠。
      const hasPositionCost = Number.isFinite(Number(positionCost)) && Number(positionCost) > 0;
      const segments = buildCostSegmentOverlays(markers, bars)
        .filter((segment) => !(hasPositionCost && segment.extendData.open));
      if (segments.length) chart.createOverlay(segments, "candle_pane");
    }
  }, [markers, bars, trainingKey, costKey, showCostSegments]);

  useEffect(() => {
    const chart = chartRef.current;
    if (!chart || !tradeRange) return undefined;
    // 等待 applyNewData 完成布局，只定位一次，之后保留用户的缩放和拖动。
    let frame;
    const fit = () => {
      if (fitTrades(chart, tradeRange)) chart.unsubscribeAction("onDataReady", schedule);
    };
    function schedule() {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(fit);
    }
    chart.subscribeAction("onDataReady", schedule);
    schedule();
    return () => {
      cancelAnimationFrame(frame);
      chart.unsubscribeAction("onDataReady", schedule);
    };
  }, [tradeRange, dataVersion]);

  const handleZoom = (scale) => {
    const chart = chartRef.current;
    if (!chart || !bars.length) return;
    // 翻看历史时锚定可视区中心，避免缩放把视图拉回最新处；
    // 已在数据右端时仍锚定最后一根，保证最新 K 线不被挤出屏幕。
    const lastIndex = chart.getDataList().length - 1;
    const { from = 0, to = lastIndex + 1 } = chart.getVisibleRange() || {};
    const atRightEdge = to >= lastIndex + 1;
    const anchor = atRightEdge
      ? Math.max(0, lastIndex)
      : Math.max(0, Math.min(lastIndex, Math.round((from + to) / 2)));
    chart.zoomAtDataIndex(scale, anchor, 100);
  };
  const resetZoom = () => {
    const chart = chartRef.current;
    if (!chart) return;
    if (fitTrades(chart, tradeRange)) return;
    chart.setBarSpace(8);
    chart.scrollToRealTime(100);
  };

  const [drawTool, setDrawTool] = useState(null);
  const [drawingCount, setDrawingCount] = useState(0);
  const drawingIdsRef = useRef(new Set());
  const drawingHistoryRef = useRef([]);
  const drawingProgressRef = useRef(null);

  // 防抖保存：画完、拖动、删除后统一把当前 scope 的划线回传父组件落库。
  const persistDrawings = useCallback(() => {
    if (suppressPersistRef.current) return;
    if (persistTimerRef.current) clearTimeout(persistTimerRef.current);
    persistTimerRef.current = setTimeout(() => {
      persistTimerRef.current = null;
      const chart = chartRef.current;
      if (!chart || suppressPersistRef.current) return;
      const drawings = drawingHistoryRef.current
        .map((id) => chart.getOverlayById(id))
        .filter((overlay) => overlay && Array.isArray(overlay.points) && overlay.points.length)
        .map((overlay) => ({
          name: overlay.name,
          points: overlay.points
            .filter((point) => Number.isFinite(point.timestamp) && Number.isFinite(point.value))
            .map((point) => ({ timestamp: point.timestamp, value: point.value })),
        }))
        .filter((item) => item.points.length > 0);
      onDrawingsChangeRef.current?.(drawings);
    }, 350);
  }, []);
  const persistDrawingsRef = useRef(persistDrawings);
  persistDrawingsRef.current = persistDrawings;

  const forgetDrawing = useCallback((id) => {
    if (!id) return;
    drawingIdsRef.current.delete(id);
    const index = drawingHistoryRef.current.indexOf(id);
    if (index >= 0) drawingHistoryRef.current.splice(index, 1);
    setDrawingCount(drawingHistoryRef.current.length);
    persistDrawingsRef.current();
  }, []);
  const forgetDrawingRef = useRef(forgetDrawing);
  forgetDrawingRef.current = forgetDrawing;

  const overlayHandlers = (id) => ({
    onPressedMoveEnd: () => persistDrawingsRef.current(),
    onRemoved: ({ overlay }) => forgetDrawingRef.current(overlay?.id ?? id),
  });

  const cancelDrawing = useCallback(() => {
    const chart = chartRef.current;
    const id = drawingProgressRef.current;
    drawingProgressRef.current = null;
    if (chart && id) chart.removeOverlay({ id });
    if (id) {
      drawingIdsRef.current.delete(id);
      const index = drawingHistoryRef.current.indexOf(id);
      if (index >= 0) drawingHistoryRef.current.splice(index, 1);
    }
    setDrawTool(null);
    setDrawingCount(drawingHistoryRef.current.length);
    persistDrawingsRef.current();
  }, []);

  const startDrawing = useCallback((name) => {
    const chart = chartRef.current;
    const tool = DRAWING_TOOL_BY_NAME.get(name);
    if (!chart || !tool) return;
    cancelDrawing();
    let id = null;
    id = chart.createOverlay({
      name: tool.name,
      ...overlayHandlers(id),
      onDrawEnd: () => {
        drawingProgressRef.current = null;
        if (!drawingHistoryRef.current.includes(id)) drawingHistoryRef.current.push(id);
        setDrawTool(null);
        setDrawingCount(drawingHistoryRef.current.length);
        persistDrawingsRef.current();
      },
    }, "candle_pane");
    if (!id) return;
    drawingIdsRef.current.add(id);
    drawingProgressRef.current = id;
    setDrawTool(tool);
  }, [cancelDrawing]);

  const undoTool = useCallback(() => {
    cancelDrawing();
    const id = drawingHistoryRef.current.pop();
    if (id) {
      chartRef.current?.removeOverlay({ id });
      drawingIdsRef.current.delete(id);
    }
    setDrawingCount(drawingHistoryRef.current.length);
    persistDrawingsRef.current();
  }, [cancelDrawing]);

  const clearDrawings = useCallback(() => {
    const chart = chartRef.current;
    suppressPersistRef.current = true;
    drawingIdsRef.current.forEach((id) => chart?.removeOverlay({ id }));
    suppressPersistRef.current = false;
    drawingIdsRef.current.clear();
    drawingHistoryRef.current = [];
    drawingProgressRef.current = null;
    setDrawTool(null);
    setDrawingCount(0);
    persistDrawingsRef.current();
  }, []);

  // 按 scope 恢复已保存的画线；训练/个股使用不同 scope，互不套用。
  const restoreDrawings = useCallback(() => {
    const chart = chartRef.current;
    if (!chart || !restorePendingRef.current) return;
    if (savedDrawingsScopeRef.current !== drawingScopeRef.current) return;
    if (!chart.getDataList().length) return;
    restorePendingRef.current = false;
    suppressPersistRef.current = true;
    drawingIdsRef.current.forEach((id) => chart.removeOverlay({ id }));
    suppressPersistRef.current = false;
    drawingIdsRef.current.clear();
    drawingHistoryRef.current = [];
    drawingProgressRef.current = null;
    setDrawTool(null);
    const ids = [];
    (savedDrawingsRef.current || []).forEach((item) => {
      if (!Array.isArray(item?.points) || !item.points.length) return;
      let id = null;
      id = chart.createOverlay({
        name: item.name,
        points: item.points,
        ...overlayHandlers(id),
      }, "candle_pane");
      if (id) {
        ids.push(id);
        drawingIdsRef.current.add(id);
      }
    });
    drawingHistoryRef.current = ids;
    setDrawingCount(ids.length);
    if (ids.length) syncChipColumn();
  }, [syncChipColumn]);
  tryRestoreRef.current = restoreDrawings;

  // 切换股票/周期/训练会话后，旧画线清掉并等待新 scope 的保存结果。
  useEffect(() => {
    if (drawingScopeRef.current === drawingScope) return;
    drawingScopeRef.current = drawingScope;
    if (persistTimerRef.current) {
      clearTimeout(persistTimerRef.current);
      persistTimerRef.current = null;
    }
    const chart = chartRef.current;
    suppressPersistRef.current = true;
    drawingIdsRef.current.forEach((id) => chart?.removeOverlay({ id }));
    suppressPersistRef.current = false;
    drawingIdsRef.current.clear();
    drawingHistoryRef.current = [];
    drawingProgressRef.current = null;
    restorePendingRef.current = true;
    setDrawTool(null);
    setDrawingCount(0);
  }, [drawingScope]);

  useEffect(() => {
    if (!enableDrawing) return;
    if (savedDrawingsScope !== drawingScope || !Array.isArray(savedDrawings)) return;
    savedDrawingsRef.current = savedDrawings;
    restorePendingRef.current = true;
    restoreDrawings();
  }, [enableDrawing, savedDrawings, savedDrawingsScope, drawingScope, restoreDrawings]);

  const drawingMenuItems = DRAWING_TOOL_GROUPS.map((group) => ({
    type: "group",
    label: group.label,
    children: group.tools.map((tool) => ({
      key: tool.name,
      label: `${tool.label}（${tool.points} 点）`,
    })),
  }));

  return (
    <div style={fillHeight
      ? { display: "flex", flexDirection: "column", flex: "1 1 auto", minHeight: 0 }
      : undefined}>
      <Space wrap style={{ marginBottom: 8, flex: "0 0 auto" }}>
        {toolbar}
        <Button size="small" disabled={!bars.length} onClick={() => handleZoom(1.25)}>放大</Button>
        <Button size="small" disabled={!bars.length} onClick={() => handleZoom(0.8)}>缩小</Button>
        <Button size="small" disabled={!bars.length} onClick={resetZoom}>重置缩放</Button>
        {enableDrawing ? (
          <>
            <Dropdown
              trigger={["click"]}
              menu={{ items: drawingMenuItems, onClick: ({ key }) => startDrawing(key) }}
            >
              <Button size="small" icon={<EditOutlined />} disabled={!bars.length}>画图</Button>
            </Dropdown>
            {drawTool ? (
              <Tag
                color="processing"
                closable
                onClose={cancelDrawing}
                title="点击图表落点；双击完成，右键回退一点"
              >
                正在画：{drawTool.label}
              </Tag>
            ) : null}
            <Button size="small" disabled={!drawingCount} onClick={undoTool}>撤销画线</Button>
            <Button
              size="small" danger
              disabled={!drawingCount && !drawTool}
              onClick={clearDrawings}
            >
              清除画线
            </Button>
          </>
        ) : null}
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
        <div style={{
          display: "flex",
          alignItems: fillHeight ? "stretch" : "flex-start",
          flex: fillHeight ? "1 1 auto" : undefined,
          minHeight: fillHeight ? 0 : undefined,
        }}>
          <div
            style={{
              position: "relative",
              flex: "1 1 auto",
              minWidth: 0,
              height: fillHeight ? "100%" : height,
            }}
          >
            <div
              ref={rootRef}
              style={{ width: "100%", height: "100%", opacity: loading ? 0.45 : 1 }}
            />
            {overlay ? (
              <div
                style={{
                  position: "absolute",
                  inset: 0,
                  overflow: "hidden",
                  pointerEvents: "none",
                  zIndex: 5,
                }}
              >
                {overlay}
              </div>
            ) : null}
          </div>
          {chipColumn ? (
            <div
              data-testid="chip-column"
              title="筹码分布（按主图价格对齐）"
              style={{
                position: "relative", flex: "0 0 auto", width: chipColumn.width,
                height: fillHeight ? "100%" : height,
                borderLeft: "1px solid #f0f0f0",
              }}
            >
              {chipColumn.figures.map((figure, index) => (
                <div
                  key={index}
                  style={{
                    position: "absolute",
                    left: figure.attrs.x,
                    top: figure.attrs.y,
                    width: figure.attrs.width,
                    height: figure.attrs.height,
                    backgroundColor: figure.styles.color,
                  }}
                />
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
