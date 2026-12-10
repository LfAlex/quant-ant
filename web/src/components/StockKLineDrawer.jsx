import { useCallback, useEffect, useMemo, useState } from "react";
import { Alert, Button, Drawer, Empty, Space, Spin, Tabs, Typography } from "antd";
import { ExportOutlined } from "@ant-design/icons";
import { useNavigate } from "react-router-dom";
import { StockDrawerContext } from "./stockDrawerContext.js";
import StockKLineChart from "./StockKLineChart.jsx";
import StockLhbBoard from "./StockLhbBoard.jsx";
import EChart from "./EChart.jsx";
import { buildIntradayOption } from "./intraday.js";
import { DAY_K_INDICATORS } from "./lhbShared.jsx";
import { useStockChips } from "./stockChips.js";
import { api, errorText } from "../api.js";

export const STOCK_DRAWER_TABS = [
  { key: "day", label: "日 K", period: "day" },
  { key: "week", label: "周 K", period: "week" },
  { key: "month", label: "月 K", period: "month" },
  { key: "intraday", label: "当日分时" },
  { key: "lhb", label: "龙虎榜" },
];

function IntradayPanel({ symbol }) {
  const [state, setState] = useState({ loading: true, error: null, payload: null });
  useEffect(() => {
    if (!symbol) return undefined;
    let cancelled = false;
    setState({ loading: true, error: null, payload: null });
    // 用分时接口而不是直接拼分钟 K：它带昨收，涨跌幅轴和 tooltip 才有基准。
    api.get(`/api/stocks/${encodeURIComponent(symbol)}/intraday`)
      .then((payload) => {
        if (!cancelled) setState({ loading: false, error: null, payload });
      })
      .catch((err) => {
        if (!cancelled) setState({ loading: false, error: errorText(err), payload: null });
      });
    return () => {
      cancelled = true;
    };
  }, [symbol]);
  if (state.loading) {
    return <Spin style={{ display: "block", padding: 48, textAlign: "center" }} />;
  }
  if (state.error) {
    return <Alert type="warning" showIcon message={`分时数据不可用：${state.error}`} />;
  }
  const points = state.payload?.points || [];
  return points.length
    ? <EChart option={buildIntradayOption(points, state.payload.previous_close)} height={340} />
    : <Empty description="当日暂无分钟数据" />;
}

function StockKLineDrawer({ state, onClose }) {
  const navigate = useNavigate();
  const [activeTab, setActiveTab] = useState("day");
  const symbol = state?.symbol;
  // 日/周/月共用同一份筹码，悬停切换交易日后按日期重取；龙虎榜指定日期时以该日为基准。
  const { chips, chipLoading, handleCrosshair } = useStockChips(symbol, state?.lhbDate || null);

  useEffect(() => {
    if (state) setActiveTab(state.initialTab || "day");
  }, [state]);

  const goDetail = () => {
    if (!symbol) return;
    navigate(`/stocks/${encodeURIComponent(symbol)}`);
    onClose();
  };

  const items = STOCK_DRAWER_TABS.map((tab) => {
    if (tab.key === "lhb") {
      return {
        key: tab.key,
        label: tab.label,
        children: symbol
          ? <StockLhbBoard symbol={symbol} name={state?.name} initialDate={state?.lhbDate} />
          : null,
      };
    }
    if (tab.key === "intraday") {
      return {
        key: tab.key,
        label: tab.label,
        children: symbol ? <IntradayPanel symbol={symbol} /> : null,
      };
    }
    return {
      key: tab.key,
      label: tab.label,
      children: symbol ? (
        <StockKLineChart
          key={`${symbol}-${tab.period}-${state?.lhbDate || ""}`}
          symbol={symbol}
          period={tab.period}
          end={state?.lhbDate || undefined}
          realtime={false}
          indicators={DAY_K_INDICATORS}
          chipDistribution={chips}
          chipLoading={chipLoading}
          onCrosshairChange={handleCrosshair}
        />
      ) : null,
    };
  });

  return (
    <Drawer
      title={state ? `${state.name || symbol} ${symbol} · 个股下钻` : "个股下钻"}
      open={Boolean(state)}
      onClose={onClose}
      width={1100}
      destroyOnHidden
      extra={state ? (
        <Button type="primary" icon={<ExportOutlined />} onClick={goDetail}>
          查看详情
        </Button>
      ) : null}
    >
      <Space direction="vertical" size={12} style={{ width: "100%" }}>
        <Alert
          type="info"
          showIcon
          message="点击右上角「查看详情」可跳转到个股行情全部内容"
          description={(
            <Typography.Text type="secondary">
              下钻弹窗提供日/周/月 K、当日分时与龙虎榜历史上榜记录；龙虎榜只披露席位当日汇总金额，不含成交时点与价位。
            </Typography.Text>
          )}
        />
        <Tabs activeKey={activeTab} onChange={setActiveTab} items={items} destroyOnHidden />
      </Space>
    </Drawer>
  );
}

export function StockDrawerProvider({ children }) {
  const [state, setState] = useState(null);
  const openStockDrawer = useCallback((options) => {
    if (!options?.symbol) return;
    setState({
      symbol: options.symbol,
      name: options.name || "",
      initialTab: options.initialTab || "day",
      lhbDate: options.lhbDate || null,
    });
  }, []);
  const closeStockDrawer = useCallback(() => setState(null), []);
  const value = useMemo(
    () => ({ openStockDrawer, closeStockDrawer }),
    [openStockDrawer, closeStockDrawer],
  );
  return (
    <StockDrawerContext.Provider value={value}>
      {children}
      <StockKLineDrawer state={state} onClose={closeStockDrawer} />
    </StockDrawerContext.Provider>
  );
}

export default StockDrawerProvider;
