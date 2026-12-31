const UP = "#d9363e";
const DOWN = "#159a75";

const MIN_PRICE_DEVIATION = 0.01;
// 在最大偏差外再留 15% 余量：一字涨停/跌停时价格线不会压在坐标轴边缘。
const DEVIATION_PADDING = 1.15;

function isFiniteNumber(value) {
  return value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value));
}

function formatNumber(value, digits = 2) {
  return isFiniteNumber(value) ? Number(value).toFixed(digits) : "-";
}

const PREVIEW_LABELS = new Set(["09:30", "10:30", "11:30", "13:30", "14:30", "15:00"]);

/** 悬停预览用的紧凑分时图：只保留价格线与昨收线，坐标轴尽量少占空间。 */
export function buildIntradayPreviewOption(points, previousClose) {
  const times = points.map((item) => item.time);
  const previous = Number(previousClose);
  const hasPreviousClose = isFiniteNumber(previousClose) && previous > 0;

  return {
    animation: false,
    tooltip: { show: false },
    grid: { left: 42, right: 10, top: 12, bottom: 20 },
    xAxis: {
      type: "category",
      data: times,
      boundaryGap: false,
      axisTick: { show: false },
      axisLine: { lineStyle: { color: "#d9d9d9" } },
      axisLabel: {
        fontSize: 10,
        hideOverlap: true,
        formatter: (value) => (PREVIEW_LABELS.has(value) ? value : ""),
      },
    },
    yAxis: {
      type: "value",
      scale: true,
      splitNumber: 2,
      axisLabel: { fontSize: 10, formatter: (value) => Number(value).toFixed(2) },
      splitLine: { lineStyle: { color: "#eef1f6" } },
    },
    series: [
      {
        name: "价格",
        type: "line",
        data: points.map((item) => item.close),
        showSymbol: false,
        lineStyle: { color: "#1677ff", width: 1.2 },
        markLine: hasPreviousClose
          ? {
              silent: true,
              symbol: "none",
              data: [
                {
                  yAxis: previous,
                  label: {
                    show: true,
                    formatter: "昨收",
                    position: "insideEndTop",
                    fontSize: 9,
                    color: "#8c8c8c",
                  },
                  lineStyle: { color: "#8c8c8c", type: "dashed" },
                },
              ],
            }
          : undefined,
      },
    ],
  };
}

export function buildIntradayOption(points, previousClose, cost = null) {
  let cumulativeVolume = 0;
  let cumulativeAmount = 0;
  const times = points.map((item) => item.time);
  const average = points.map((item) => {
    cumulativeVolume += isFiniteNumber(item.volume) ? Number(item.volume) : 0;
    cumulativeAmount += isFiniteNumber(item.amount) ? Number(item.amount) : 0;
    return cumulativeVolume > 0 ? cumulativeAmount / cumulativeVolume : null;
  });
  const previous = Number(previousClose);
  const hasPreviousClose = isFiniteNumber(previousClose) && previous > 0;
  const costValue = Number(cost);
  const hasCost = isFiniteNumber(cost) && costValue > 0;
  const valuesForDeviation = [...points.map((item) => item.close), ...average].filter(isFiniteNumber);
  if (hasCost) valuesForDeviation.push(costValue);
  const maximumDeviation = hasPreviousClose
    ? Math.max(0, ...valuesForDeviation.map((value) => Math.abs(Number(value) / previous - 1)))
    : 0;
  const deviation = Math.max(maximumDeviation * DEVIATION_PADDING, MIN_PRICE_DEVIATION);
  const tooltipFormatter = (params) => {
    const items = Array.isArray(params) ? params : [params];
    const index = items[0]?.dataIndex;
    const point = points[index];
    if (!point) return "";
    const change = hasPreviousClose && isFiniteNumber(point.close)
      ? (Number(point.close) / previous - 1) * 100
      : null;
    return [
      `时间：${point.time || items[0]?.axisValue || "-"}`,
      `价格：${formatNumber(point.close)}`,
      `均价：${formatNumber(average[index])}`,
      `涨跌幅：${change === null ? "-" : `${change > 0 ? "+" : ""}${change.toFixed(2)}%`}`,
      `成交量：${formatNumber(point.volume, 0)}`,
      `成交额：${formatNumber(point.amount)}`,
    ].join("<br/>");
  };

  const markLineData = [];
  if (hasPreviousClose) {
    markLineData.push({
      yAxis: previous,
      // 轴上的 0.00% 标签就在线上，标签挪到线右上方避免两段文字叠在一起。
      label: { formatter: "昨收 / 0%", position: "insideEndTop" },
      lineStyle: { color: "#8c8c8c", type: "dashed" },
    });
  }
  if (hasCost) {
    markLineData.push({
      yAxis: costValue,
      label: { formatter: `持仓成本 ${costValue.toFixed(2)}` },
      lineStyle: { color: "#a16207", type: "dashed" },
    });
  }

  return {
    animation: false,
    axisPointer: { link: [{ xAxisIndex: "all" }] },
    tooltip: { trigger: "axis", formatter: tooltipFormatter },
    legend: { top: 0, data: ["价格", "均价"] },
    grid: [
      { left: 62, right: 62, top: 38, height: 225 },
      { left: 62, right: 62, top: 296, height: 80 },
    ],
    xAxis: [
      { gridIndex: 0, type: "category", data: times, boundaryGap: false, axisLabel: { show: false } },
      { gridIndex: 1, type: "category", data: times, boundaryGap: false, axisLabel: { hideOverlap: true } },
    ],
    yAxis: [
      {
        gridIndex: 0,
        type: "value",
        scale: true,
        name: "价格",
        position: "left",
        min: hasPreviousClose ? previous * (1 - deviation) : undefined,
        max: hasPreviousClose ? previous * (1 + deviation) : undefined,
        axisLabel: { formatter: (value) => Number(value).toFixed(2) },
        splitLine: { lineStyle: { color: "#eef1f6" } },
      },
      {
        gridIndex: 0,
        type: "value",
        name: "涨跌幅",
        position: "right",
        show: hasPreviousClose,
        min: hasPreviousClose ? -deviation * 100 : undefined,
        max: hasPreviousClose ? deviation * 100 : undefined,
        axisLabel: { formatter: (value) => `${Number(value).toFixed(2)}%` },
        splitLine: { show: false },
      },
      { gridIndex: 1, type: "value", scale: true, name: "成交量(股)" },
    ],
    series: [
      {
        name: "价格",
        type: "line",
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: points.map((item) => item.close),
        showSymbol: false,
        lineStyle: { color: "#1677ff", width: 1.5 },
        markLine: markLineData.length
          ? {
              silent: true,
              symbol: "none",
              data: markLineData,
            }
          : undefined,
      },
      {
        name: "均价",
        type: "line",
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: average,
        showSymbol: false,
        lineStyle: { color: "#fa8c16", width: 1.2 },
      },
      {
        name: "成交量",
        type: "bar",
        xAxisIndex: 1,
        yAxisIndex: 2,
        data: points.map((item, index) => ({
          value: item.volume,
          itemStyle: {
            color: index > 0 && Number(item.close) < Number(points[index - 1].close) ? DOWN : UP,
          },
        })),
      },
    ],
  };
}
