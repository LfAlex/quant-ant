import { useEffect, useMemo, useState } from "react";
import { Alert, Card, Empty, Segmented, Space, Spin, Typography } from "antd";
import EChart from "./EChart.jsx";
import { api, errorText } from "../api.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";

const GROUPS = [
  { key: "沪深京", color: "#2f6fed" },
  { key: "沪深", color: "#13c2c2" },
  { key: "上证", color: "#d9363e" },
  { key: "北证", color: "#722ed1" },
  { key: "创业板", color: "#fa8c16" },
  { key: "科创板", color: "#52c41a" },
];

const WINDOWS = [
  { value: 20, label: "近 20 日" },
  { value: 60, label: "近 60 日" },
  { value: 120, label: "近 120 日" },
];

// embedded=true 时去掉自身 Card 外壳，供「大盘指数 / 市场量能」切换容器复用；
// 独立页面 MarketVolumePage 不传该参数，行为保持原样。
export default function MarketVolumePanel({ embedded = false }) {
  const { tradeDate, error: dateError } = useLatestTradeDate(undefined, { dataOnly: true });
  const [windowDays, setWindowDays] = useState(20);
  const [payload, setPayload] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!tradeDate) return undefined;
    let cancelled = false;
    setLoading(true);
    setError(null);
    const start = tradeDate.subtract(Math.ceil(windowDays * 1.6), "day").format("YYYY-MM-DD");
    const end = tradeDate.format("YYYY-MM-DD");
    api.get("/api/market/volume", { start, end })
      .then((data) => {
        if (!cancelled) setPayload(data);
      })
      .catch((reason) => {
        if (!cancelled) setError(errorText(reason));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [tradeDate, windowDays]);

  const dates = useMemo(() => (payload?.dates || []).slice(-windowDays), [payload, windowDays]);
  const option = useMemo(() => {
    if (!dates.length) return null;
    const series = payload?.series || {};
    return {
      tooltip: {
        trigger: "axis",
        axisPointer: { type: "shadow" },
        valueFormatter: (value) => `${Number(value || 0).toLocaleString("zh-CN", { maximumFractionDigits: 2 })} 亿`,
      },
      legend: { top: 0, type: "scroll" },
      grid: { left: 58, right: 16, top: 42, bottom: 28 },
      xAxis: { type: "category", data: dates.map((day) => day.slice(5)) },
      yAxis: { type: "value", name: "亿元" },
      series: GROUPS.map((group) => ({
        name: group.key,
        type: "bar",
        data: (series[group.key] || []).slice(-windowDays),
        itemStyle: { color: group.color },
      })),
    };
  }, [dates, payload, windowDays]);

  const message = error || dateError;
  const controls = (
    <Segmented
      size="small"
      value={windowDays}
      onChange={setWindowDays}
      options={WINDOWS}
    />
  );
  const body = message ? (
    <Alert type="warning" showIcon message={`量能数据不可用：${message}`} />
  ) : option ? (
    <Space direction="vertical" style={{ width: "100%" }} size={8}>
      <Typography.Text type="secondary">
        按个股日成交额汇总，单位：亿元；各板块口径存在包含关系（如沪深京包含沪深、北证）。
      </Typography.Text>
      <EChart option={option} height={360} />
    </Space>
  ) : (
    <Empty description={loading ? "加载中" : "暂无量能数据"} />
  );

  if (embedded) {
    return (
      <div className="market-pane-inner">
        <div className="market-pane-controls">{controls}</div>
        <Spin spinning={loading}>{body}</Spin>
      </div>
    );
  }
  return (
    <Card title="市场量能" extra={controls} loading={loading}>
      {body}
    </Card>
  );
}
