import { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Drawer,
  Empty,
  Row,
  Segmented,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import EChart from "../components/EChart.jsx";
import OriginBadge from "../components/OriginBadge.jsx";
import StockKLineChart, { shiftDate } from "../components/StockKLineChart.jsx";
import StockLink from "../components/StockLink.jsx";
import {
  errorText,
  evaluateStrategyHealth,
  paperPortfolioDetail,
  paperPortfolioTrades,
  paperPortfolios,
  paperRebuild,
  paperSymbolTrades,
  strategyHealth,
} from "../api.js";

const { Text } = Typography;

const HEALTH_META = {
  ok: { color: "success", label: "健康" },
  watch: { color: "warning", label: "观察" },
  alert: { color: "error", label: "告警" },
};

function pct(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

function money(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export const SYMBOL_STATUS_META = {
  holding: { color: "processing", label: "持仓中" },
  closed: { color: "default", label: "已清仓" },
};

export const BUY_REASON_LABELS = {
  signal: "策略信号买入",
  rebalance: "调仓买入",
};

export const SELL_REASON_LABELS = {
  rebalance: "调仓卖出",
  stop_loss: "止损",
  take_profit: "止盈",
  max_holding: "持有到期",
};

export function tradeReasonLabel(trade) {
  if (!trade?.reason) {
    return trade?.side === "buy" ? BUY_REASON_LABELS.signal : "-";
  }
  const labels = trade.side === "buy" ? BUY_REASON_LABELS : SELL_REASON_LABELS;
  return labels[trade.reason] || trade.reason;
}

export function tradeSignalDetail(trade) {
  if (trade?.side !== "buy" || trade?.reason !== "signal") {
    return null;
  }
  return trade.signal_reason || null;
}

export function filterSymbols(items = [], status = "all") {
  if (status === "all") {
    return items;
  }
  return items.filter((item) => item.status === status);
}

function signColor(value) {
  const number = Number(value);
  if (!Number.isFinite(number) || number === 0) {
    return undefined;
  }
  return { color: number > 0 ? "#cf1322" : "#159a75" };
}

function MetricsCards({ detail }) {
  const metrics = detail?.metrics || {};
  const items = [
    { title: "期初资金", value: money(detail?.initial_cash, 0) },
    { title: "期末资产", value: money(metrics.final_nav ?? detail?.latest_nav) },
    { title: "累计收益", value: pct(metrics.total_return) },
    { title: "年化收益", value: pct(metrics.annualized_return) },
    {
      title: "最大回撤",
      value: pct(metrics.max_drawdown ?? detail?.latest_drawdown),
      danger: true,
    },
    { title: "夏普", value: metrics.sharpe_ratio?.toFixed?.(3) ?? "-" },
    { title: "持仓数", value: detail?.position_count ?? 0 },
    { title: "成交笔数", value: metrics.n_trades ?? 0 },
  ];
  return (
    <div className="stat-grid">
      {items.map((item) => (
        <Card key={item.title}>
          <Statistic
            title={item.title}
            value={item.value}
            valueStyle={item.danger ? { color: "#cf1322" } : undefined}
          />
        </Card>
      ))}
    </div>
  );
}

function NavChart({ nav, initialCash }) {
  if (!nav?.length) {
    return <Empty description="暂无净值数据，先执行一次重算" />;
  }
  const base = Number(initialCash) || Number(nav[0]?.nav) || 0;
  const normalize = (value) =>
    base > 0 && value !== null && value !== undefined ? Number(value) / base : null;
  const hasBenchmark = nav.some((point) => point.benchmark_nav !== null);
  const option = {
    tooltip: { trigger: "axis", valueFormatter: (value) => Number(value).toFixed(4) },
    legend: { top: 0 },
    grid: { left: 56, right: 20, top: 34, bottom: 40 },
    xAxis: { type: "category", data: nav.map((point) => point.trade_date) },
    yAxis: { type: "value", scale: true, name: "净值" },
    dataZoom: [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }],
    series: [
      {
        name: "模拟组合",
        type: "line",
        showSymbol: false,
        smooth: true,
        data: nav.map((point) => normalize(point.nav)),
        itemStyle: { color: "#2f6fed" },
        areaStyle: { opacity: 0.12 },
      },
      ...(hasBenchmark
        ? [
            {
              name: "基准",
              type: "line",
              showSymbol: false,
              smooth: true,
              data: nav.map((point) => normalize(point.benchmark_nav)),
              itemStyle: { color: "#8c8c8c" },
              lineStyle: { type: "dashed" },
            },
          ]
        : []),
    ],
  };
  return <EChart option={option} height={340} />;
}

function DrawdownChart({ nav }) {
  if (!nav?.length) {
    return null;
  }
  const option = {
    tooltip: {
      trigger: "axis",
      valueFormatter: (value) => `${Number(value).toFixed(2)}%`,
    },
    grid: { left: 56, right: 20, top: 30, bottom: 40 },
    xAxis: { type: "category", data: nav.map((point) => point.trade_date) },
    yAxis: {
      type: "value",
      name: "回撤 %",
      axisLabel: { formatter: (value) => `${value}%` },
    },
    dataZoom: [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }],
    series: [
      {
        name: "回撤",
        type: "line",
        showSymbol: false,
        data: nav.map((point) => Number((Number(point.drawdown || 0) * 100).toFixed(4))),
        itemStyle: { color: "#d4380d" },
        areaStyle: { opacity: 0.2 },
      },
    ],
  };
  return <EChart option={option} height={220} />;
}

function HealthPanel({ health, onRefresh, refreshing }) {
  if (!health) {
    return null;
  }
  const meta = HEALTH_META[health.status] || HEALTH_META.ok;
  const metrics = health.metrics || {};
  const facts = [
    { label: "近 20 日超额", value: pct(metrics.excess_return_20d) },
    { label: "近期胜率", value: pct(metrics.hit_rate_recent) },
    { label: "基线胜率", value: pct(metrics.hit_rate_baseline) },
    { label: "回测年化", value: pct(metrics.backtest_annualized) },
  ];
  return (
    <Card
      title="策略健康"
      extra={
        <Space>
          <Tag color={meta.color}>{meta.label}</Tag>
          <Text type="secondary">{health.as_of}</Text>
          <Button
            size="small"
            icon={<ReloadOutlined />}
            loading={refreshing}
            onClick={onRefresh}
          >
            重新体检
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size={10} style={{ width: "100%" }}>
        <Space size={24} wrap>
          <Statistic title="健康分" value={health.score ?? "-"} suffix="/ 100" />
          {facts.map((item) => (
            <Statistic key={item.label} title={item.label} value={item.value} />
          ))}
        </Space>
        <Space direction="vertical" size={2}>
          {(health.reasons || []).map((reason) => (
            <Text key={reason} type={health.status === "alert" ? "danger" : undefined}>
              · {reason}
            </Text>
          ))}
        </Space>
      </Space>
    </Card>
  );
}

function TradeReasonTag({ trade }) {
  const color = trade.side === "buy" ? "red" : trade.reason === "stop_loss" ? "volcano" : "green";
  const detail = tradeSignalDetail(trade);
  return (
    <Space direction="vertical" size={0}>
      <Tag color={color}>{tradeReasonLabel(trade)}</Tag>
      {detail ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          信号：{detail}
        </Text>
      ) : null}
    </Space>
  );
}

const symbolDetailTradeColumns = [
  { title: "成交日", dataIndex: "trade_date", width: 100 },
  { title: "信号日", dataIndex: "signal_date", width: 100 },
  {
    title: "方向",
    dataIndex: "side",
    width: 70,
    render: (value) =>
      value === "buy" ? <Tag color="red">买入</Tag> : <Tag color="green">卖出</Tag>,
  },
  { title: "数量", dataIndex: "quantity", width: 90, align: "right" },
  { title: "价格", dataIndex: "price", width: 90, align: "right", render: (v) => money(v, 3) },
  {
    title: "成本",
    dataIndex: "cost",
    width: 90,
    align: "right",
    render: (value) => (value === null || value === undefined ? "-" : money(value, 3)),
  },
  {
    title: "盈亏",
    dataIndex: "pnl",
    width: 110,
    align: "right",
    render: (value) => (
      <span style={signColor(value)}>
        {value === null || value === undefined ? "-" : money(value, 2)}
      </span>
    ),
  },
  {
    title: "持有(日)",
    dataIndex: "holding_days",
    width: 80,
    align: "right",
    render: (value) => (value === null || value === undefined ? "-" : value),
  },
  { title: "费用", dataIndex: "fee", width: 80, align: "right", render: (v) => money(v, 2) },
  {
    title: "原因",
    dataIndex: "reason",
    width: 180,
    render: (_value, record) => <TradeReasonTag trade={record} />,
  },
];

function SymbolDrawer({ portfolio, symbolItem, onClose }) {
  const [trades, setTrades] = useState([]);
  const [loading, setLoading] = useState(false);
  const portfolioId = portfolio?.portfolio_id;
  const symbol = symbolItem?.symbol;

  useEffect(() => {
    let cancelled = false;
    if (!portfolioId || !symbol) {
      setTrades([]);
      setLoading(false);
      return undefined;
    }
    setLoading(true);
    paperSymbolTrades(portfolioId, symbol)
      .then((rows) => {
        if (!cancelled) {
          setTrades(rows || []);
        }
      })
      .catch((error) => {
        if (!cancelled) {
          setTrades([]);
          message.error(errorText(error));
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [portfolioId, symbol]);

  if (!symbolItem) {
    return null;
  }
  const meta = SYMBOL_STATUS_META[symbolItem.status] || SYMBOL_STATUS_META.closed;
  const metrics = [
    ["已实现盈亏", money(symbolItem.realized_pnl), symbolItem.realized_pnl],
    [
      "浮动盈亏",
      symbolItem.open_pnl === null || symbolItem.open_pnl === undefined
        ? "-"
        : money(symbolItem.open_pnl),
      symbolItem.open_pnl,
    ],
    ["合计盈亏", money(symbolItem.total_pnl), symbolItem.total_pnl],
    ["收益率", pct(symbolItem.return_pct), symbolItem.return_pct],
    ["成交笔数", `${symbolItem.trades}（买 ${symbolItem.buys} / 卖 ${symbolItem.sells}）`, 0],
    [
      "平均持有",
      symbolItem.avg_holding_days === null || symbolItem.avg_holding_days === undefined
        ? "-"
        : `${Number(symbolItem.avg_holding_days).toFixed(1)} 日`,
      0,
    ],
    [
      "当前持仓",
      symbolItem.quantity ? `${Number(symbolItem.quantity).toLocaleString("zh-CN")} 股` : "已清仓",
      0,
    ],
    [
      "最近成交",
      symbolItem.last_trade_date || "-",
      0,
    ],
  ];
  return (
    <Drawer
      open
      onClose={onClose}
      width={1000}
      title={`${symbolItem.name || "名称加载中"}（${symbolItem.symbol}）`}
      extra={<Tag color={meta.color}>{meta.label}</Tag>}
    >
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Row gutter={[16, 16]}>
          {metrics.map(([title, value, source]) => (
            <Col key={title} xs={12} sm={8} lg={6}>
              <Statistic
                title={title}
                value={value}
                valueStyle={{ fontSize: 20, ...signColor(source) }}
              />
            </Col>
          ))}
        </Row>
        <Card
          title="K 线买卖点"
          size="small"
          extra={<Text type="secondary">B 买入 / S 卖出，标注买卖原因</Text>}
        >
          {loading ? (
            <Spin />
          ) : (
            <StockKLineChart
              symbol={symbolItem.symbol}
              period="day"
              adjust="hfq"
              realtime={false}
              indicators={{ ma: true }}
              start={portfolio?.start_date ? shiftDate(portfolio.start_date, -60) : undefined}
              end={portfolio?.end_date || undefined}
              tradeMarkers={trades}
              showTradeCost
              positionCost={symbolItem.status === "holding" ? symbolItem.avg_cost : null}
            />
          )}
        </Card>
        <Card title={`操作明细（${trades.length}）`} size="small">
          <Table
            size="small"
            rowKey={(record, index) => `${record.trade_date}-${record.side}-${index}`}
            loading={loading}
            dataSource={trades}
            columns={symbolDetailTradeColumns}
            pagination={{ defaultPageSize: 10, hideOnSinglePage: true }}
            scroll={{ x: 1000 }}
            locale={{ emptyText: <Empty description="该股没有成交记录" /> }}
          />
        </Card>
      </Space>
    </Drawer>
  );
}

export default function PortfolioPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [portfolios, setPortfolios] = useState([]);
  const [detail, setDetail] = useState(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [rebuilding, setRebuilding] = useState(false);
  const [healthMap, setHealthMap] = useState({});
  const [healthChecking, setHealthChecking] = useState(false);
  const [symbolStatus, setSymbolStatus] = useState("all");
  const [detailSymbol, setDetailSymbol] = useState(null);
  const [trades, setTrades] = useState([]);
  const [tradesLoading, setTradesLoading] = useState(false);
  const [tradeDay, setTradeDay] = useState(null);
  const [tradeDayPortfolio, setTradeDayPortfolio] = useState(null);
  const selectedId = searchParams.get("id");

  const loadDetail = useCallback(async (portfolioId) => {
    if (!portfolioId) {
      setDetail(null);
      return;
    }
    setDetailLoading(true);
    try {
      const data = await paperPortfolioDetail(portfolioId);
      setDetail(data);
      // 成交流水默认只看最近交易日的操作，可切换日期单日查询。
      const latestDay = data?.latest_trade_date || data?.end_date || null;
      setTradeDay(latestDay ? dayjs(latestDay) : null);
      setTradeDayPortfolio(String(portfolioId));
    } catch (error) {
      setDetail(null);
      message.error(errorText(error));
    } finally {
      setDetailLoading(false);
    }
  }, []);

  const loadList = useCallback(async () => {
    setLoading(true);
    try {
      const rows = await paperPortfolios();
      setPortfolios(rows || []);
      return rows || [];
    } catch (error) {
      message.error(errorText(error));
      return [];
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadList().then((rows) => {
      if (!rows.length || selectedId) {
        return;
      }
      const first = rows.find((row) => row.status === "active") || rows[0];
      setSearchParams({ id: String(first.portfolio_id) }, { replace: true });
    });
  }, [loadList, selectedId, setSearchParams]);

  const loadHealth = useCallback(async () => {
    try {
      const rows = await strategyHealth();
      setHealthMap(Object.fromEntries((rows || []).map((row) => [row.strategy_id, row])));
    } catch {
      setHealthMap({});
    }
  }, []);

  useEffect(() => {
    loadHealth();
  }, [loadHealth]);

  useEffect(() => {
    loadDetail(selectedId);
  }, [loadDetail, selectedId]);

  useEffect(() => {
    if (!selectedId || !tradeDay || String(tradeDayPortfolio) !== String(selectedId)) {
      setTrades([]);
      return undefined;
    }
    const day = tradeDay.format("YYYY-MM-DD");
    let cancelled = false;
    setTradesLoading(true);
    paperPortfolioTrades(selectedId, { start: day, end: day })
      .then((rows) => {
        if (!cancelled) {
          setTrades(rows || []);
        }
      })
      .catch((error) => {
        if (!cancelled) {
          setTrades([]);
          message.error(errorText(error));
        }
      })
      .finally(() => {
        if (!cancelled) {
          setTradesLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedId, tradeDay, tradeDayPortfolio]);

  const recheckHealth = async () => {
    setHealthChecking(true);
    try {
      const summary = await evaluateStrategyHealth();
      message.success(
        `体检完成：${summary.evaluated} 个策略，健康 ${summary.ok}、观察 ${summary.watch}、告警 ${summary.alert}`
      );
      await loadHealth();
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setHealthChecking(false);
    }
  };

  const options = useMemo(
    () =>
      portfolios.map((row) => ({
        value: String(row.portfolio_id),
        label: `${row.name}${row.status === "active" ? "" : "（已停用）"}`,
      })),
    [portfolios]
  );

  const rebuild = async () => {
    setRebuilding(true);
    try {
      const result = await paperRebuild();
      if (result.failures?.length) {
        message.warning(
          `重算完成，${result.failures.length} 个组合失败：${result.failures[0].error || ""}`
        );
      } else {
        message.success(`已重算 ${result.portfolios} 个组合（${result.nav_days} 个净值日）`);
      }
      const rows = await loadList();
      const current = selectedId || String(rows[0]?.portfolio_id || "");
      if (current) {
        await loadDetail(current);
      }
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setRebuilding(false);
    }
  };

  const symbolRows = useMemo(() => detail?.symbols || [], [detail]);
  const filteredSymbols = useMemo(
    () => filterSymbols(symbolRows, symbolStatus),
    [symbolRows, symbolStatus]
  );
  const holdingCount = symbolRows.filter((item) => item.status === "holding").length;
  const nameBySymbol = useMemo(
    () => new Map(symbolRows.map((item) => [item.symbol, item.name])),
    [symbolRows]
  );
  const detailSymbolItem = useMemo(
    () => symbolRows.find((item) => item.symbol === detailSymbol) || null,
    [symbolRows, detailSymbol]
  );

  const symbolColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (symbol, record) => <StockLink symbol={symbol} name={record.name} />,
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 90,
      render: (value) => {
        const meta = SYMBOL_STATUS_META[value] || SYMBOL_STATUS_META.closed;
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: "成交笔数",
      dataIndex: "trades",
      width: 110,
      align: "right",
      render: (value, record) => `${value}（买 ${record.buys} / 卖 ${record.sells}）`,
    },
    {
      title: "已实现盈亏",
      dataIndex: "realized_pnl",
      width: 120,
      align: "right",
      render: (value) => <span style={signColor(value)}>{money(value)}</span>,
    },
    {
      title: "浮动盈亏",
      dataIndex: "open_pnl",
      width: 120,
      align: "right",
      render: (value) =>
        value === null || value === undefined ? (
          "-"
        ) : (
          <span style={signColor(value)}>{money(value)}</span>
        ),
    },
    {
      title: "合计盈亏",
      dataIndex: "total_pnl",
      width: 120,
      align: "right",
      sorter: (a, b) => Number(a.total_pnl || 0) - Number(b.total_pnl || 0),
      render: (value) => <span style={signColor(value)}>{money(value)}</span>,
    },
    {
      title: "收益率",
      dataIndex: "return_pct",
      width: 100,
      align: "right",
      sorter: (a, b) => Number(a.return_pct || 0) - Number(b.return_pct || 0),
      render: (value) => <span style={signColor(value)}>{pct(value)}</span>,
    },
    {
      title: "平均持有",
      dataIndex: "avg_holding_days",
      width: 100,
      align: "right",
      render: (value) =>
        value === null || value === undefined ? "-" : `${Number(value).toFixed(1)} 日`,
    },
    {
      title: "持仓(股)",
      dataIndex: "quantity",
      width: 110,
      align: "right",
      render: (value) => (value ? Number(value).toLocaleString("zh-CN") : "-"),
    },
    {
      title: "成本 / 现价",
      dataIndex: "avg_cost",
      width: 150,
      align: "right",
      render: (value, record) =>
        record.status === "holding"
          ? `${money(value, 3)} / ${money(record.last_price, 3)}`
          : "-",
    },
    {
      title: "操作日",
      dataIndex: "last_trade_date",
      width: 110,
      sorter: (a, b) => String(a.last_trade_date || "").localeCompare(String(b.last_trade_date || "")),
      defaultSortOrder: "descend",
    },
  ];

  const tradeColumns = [
    { title: "成交日", dataIndex: "trade_date", width: 110 },
    { title: "信号日", dataIndex: "signal_date", width: 110 },
    {
      title: "方向",
      dataIndex: "side",
      width: 70,
      render: (value) =>
        value === "buy" ? <Tag color="red">买入</Tag> : <Tag color="green">卖出</Tag>,
    },
    {
      title: "代码",
      dataIndex: "symbol",
      width: 120,
      render: (symbol) => (
        <a
          href={`/stocks/${encodeURIComponent(symbol)}`}
          title="查看该股买卖 K 线"
          onClick={(event) => {
            event.preventDefault();
            event.stopPropagation();
            setDetailSymbol(symbol);
          }}
        >
          {nameBySymbol.get(symbol) || symbol}
        </a>
      ),
    },
    {
      title: "数量",
      dataIndex: "quantity",
      width: 100,
      align: "right",
      render: (value) => Number(value || 0).toLocaleString("zh-CN"),
    },
    {
      title: "价格",
      dataIndex: "price",
      width: 100,
      align: "right",
      render: (value) => money(value, 3),
    },
    {
      title: "金额",
      dataIndex: "amount",
      width: 130,
      align: "right",
      render: (value) => money(value, 0),
    },
    {
      title: "费用",
      dataIndex: "fee",
      width: 90,
      align: "right",
      render: (value) => money(value, 2),
    },
    {
      title: "原因",
      dataIndex: "reason",
      width: 180,
      render: (_value, record) => <TradeReasonTag trade={record} />,
    },
  ];

  return (
    <div className="page-stack">
      <Card>
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Space wrap split={<span style={{ color: "#d9d9d9" }}>|</span>}>
            <Typography.Title level={4} style={{ margin: 0 }}>
              模拟组合
            </Typography.Title>
            {detail ? <OriginBadge item={detail} /> : null}
            <Text type="secondary">
              自动跟随启用策略，按实际信号次日开盘回放，含佣金、印花税与滑点；研究口径，不构成实盘成交。
            </Text>
          </Space>
          <Space wrap>
            <Select
              style={{ minWidth: 240 }}
              placeholder="选择组合"
              value={selectedId || undefined}
              options={options}
              loading={loading}
              onChange={(value) => setSearchParams({ id: value })}
            />
            {detail?.start_date ? (
              <Text type="secondary">
                回放区间 {detail.start_date} ~ {detail.end_date}（{detail.window_days} 个交易日）
              </Text>
            ) : null}
            {detail?.nav_updated_at ? (
              <Text type="secondary">
                净值更新于 {dayjs(detail.nav_updated_at).format("MM-DD HH:mm")}
              </Text>
            ) : null}
            <Button
              icon={<ReloadOutlined />}
              loading={rebuilding}
              onClick={rebuild}
              disabled={loading}
            >
              立即重算
            </Button>
          </Space>
        </Space>
      </Card>

      {loading ? (
        <Card>
          <Spin />
        </Card>
      ) : portfolios.length === 0 ? (
        <Card>
          <Empty description="暂无模拟组合">
            <Alert
              type="info"
              showIcon
              message="启用策略后，日任务会每交易日自动重算组合；也可以点击「立即重算」手动生成。"
            />
          </Empty>
        </Card>
      ) : (
        <>
          <HealthPanel
            health={detail ? healthMap[detail.strategy_id] : null}
            onRefresh={recheckHealth}
            refreshing={healthChecking}
          />
          <MetricsCards detail={detail} />
          <Card title="净值走势" extra={<Text type="secondary">以期初资金归一</Text>}>
            {detailLoading ? (
              <Spin />
            ) : (
              <NavChart nav={detail?.nav} initialCash={detail?.initial_cash} />
            )}
          </Card>
          <Card title="回撤">
            {detailLoading ? <Spin /> : <DrawdownChart nav={detail?.nav} />}
          </Card>
          <Card
            title={`参与个股（${symbolRows.length}）`}
            extra={
              <Segmented
                size="small"
                value={symbolStatus}
                onChange={setSymbolStatus}
                options={[
                  { label: `全部 ${symbolRows.length}`, value: "all" },
                  { label: `持仓中 ${holdingCount}`, value: "holding" },
                  { label: `已清仓 ${symbolRows.length - holdingCount}`, value: "closed" },
                ]}
              />
            }
          >
            <Table
              size="small"
              rowKey="symbol"
              pagination={
                filteredSymbols.length > 20
                  ? { defaultPageSize: 20, showSizeChanger: false }
                  : false
              }
              loading={detailLoading}
              dataSource={filteredSymbols}
              columns={symbolColumns}
              onRow={(record) => ({
                onClick: () => setDetailSymbol(record.symbol),
                style: { cursor: "pointer" },
              })}
              scroll={{ x: 1250 }}
              locale={{
                emptyText: (
                  <Empty description={symbolStatus === "holding" ? "当前空仓" : "没有参与过的个股"} />
                ),
              }}
            />
          </Card>
          <Card
            title="成交流水"
            extra={(
              <Space size={12} wrap>
                <DatePicker
                  size="small"
                  value={tradeDay}
                  onChange={(value) => setTradeDay(value || null)}
                  allowClear={false}
                  format="YYYY-MM-DD"
                  placeholder="选择日期"
                />
                <Text type="secondary">共 {trades.length} 笔</Text>
              </Space>
            )}
          >
            <Table
              size="small"
              rowKey={(row) => `${row.trade_date}-${row.symbol}-${row.side}-${row.quantity}`}
              pagination={{ defaultPageSize: 20, hideOnSinglePage: true }}
              loading={tradesLoading}
              dataSource={trades}
              columns={tradeColumns}
              onRow={(record) => ({
                onClick: () => setDetailSymbol(record.symbol),
                style: { cursor: "pointer" },
              })}
              scroll={{ x: 1100 }}
              locale={{ emptyText: <Empty description="所选日期没有成交" /> }}
            />
          </Card>
          <SymbolDrawer
            portfolio={detail}
            symbolItem={detailSymbolItem}
            onClose={() => setDetailSymbol(null)}
          />
        </>
      )}
    </div>
  );
}
