import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Drawer,
  Empty,
  Popconfirm,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { ArrowLeftOutlined, DownloadOutlined, PlusOutlined } from "@ant-design/icons";
import EChart from "../components/EChart.jsx";
import LineageModal from "../components/LineageModal.jsx";
import StockKLineChart from "../components/StockKLineChart.jsx";
import StockLink from "../components/StockLink.jsx";
import { api, downloadPdf, errorText } from "../api.js";

const STATUS_COLORS = {
  running: "processing",
  done: "success",
  failed: "error",
  cancelled: "warning",
};

const STATUS_LABELS = {
  running: "执行中",
  done: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

const STATUS_OPTIONS = Object.entries(STATUS_LABELS).map(([value, label]) => ({
  value,
  label,
}));

const CHECK_COLORS = {
  pass: "success",
  warn: "warning",
  fail: "error",
};

const REBALANCE_OPTIONS = [
  { value: "daily", label: "每日" },
  { value: "weekly", label: "每周" },
  { value: "monthly", label: "每月" },
];

export function pct(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

export function num(value, digits = 4) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toFixed(digits);
}

export function filterBacktestRuns(runs, { strategyId, status } = {}) {
  return runs.filter(
    (run) =>
      (!strategyId || run.strategy_id === strategyId) &&
      (!status || run.status === status)
  );
}

export function formatMoney(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

const round2 = (value) => Math.round(Number(value) * 100) / 100;

/**
 * 旧报告没有 symbol_stats 时，用成交流水按 FIFO 估算个股盈亏。
 * 后端新报告直接带 symbol_stats（含持仓期回撤），不经过这里。
 */
export function buildSymbolStatsFromTrades(trades = []) {
  const books = new Map();
  const ensure = (symbol) => {
    if (!books.has(symbol)) {
      books.set(symbol, {
        symbol,
        trades: 0,
        buys: 0,
        sells: 0,
        buy_amount: 0,
        lots: [],
        realized: 0,
        wins: 0,
        losses: 0,
        winSum: 0,
        lossSum: 0,
        holdingSum: 0,
        holdingQty: 0,
        firstTradeDate: null,
        lastTradeDate: null,
      });
    }
    return books.get(symbol);
  };
  trades.forEach((trade) => {
    if (!trade?.symbol) return;
    const book = ensure(trade.symbol);
    book.trades += 1;
    book.firstTradeDate = book.firstTradeDate || trade.trade_date;
    book.lastTradeDate = trade.trade_date;
    const quantity = Number(trade.quantity) || 0;
    const price = Number(trade.price) || 0;
    if (trade.side === "buy") {
      book.buys += 1;
      book.buy_amount += price * quantity;
      book.lots.push({ quantity, price, date: trade.trade_date });
      return;
    }
    book.sells += 1;
    let remaining = quantity;
    let pnl = 0;
    while (remaining > 0 && book.lots.length) {
      const lot = book.lots[0];
      const matched = Math.min(remaining, lot.quantity);
      pnl += (price - lot.price) * matched;
      if (lot.date && trade.trade_date) {
        const days = Math.max(0, dayjs(trade.trade_date).diff(dayjs(lot.date), "day"));
        book.holdingSum += days * matched;
        book.holdingQty += matched;
      }
      lot.quantity -= matched;
      remaining -= matched;
      if (lot.quantity <= 0) book.lots.shift();
    }
    if (remaining > 0) pnl += price * remaining;
    pnl -= Number(trade.fee) || 0;
    book.realized += pnl;
    if (pnl > 0) {
      book.wins += 1;
      book.winSum += pnl;
    } else if (pnl < 0) {
      book.losses += 1;
      book.lossSum += Math.abs(pnl);
    }
  });
  return [...books.values()]
    .map((book) => {
      const decided = book.wins + book.losses;
      return {
        symbol: book.symbol,
        trades: book.trades,
        buys: book.buys,
        sells: book.sells,
        buy_amount: round2(book.buy_amount),
        realized_pnl: round2(book.realized),
        open_quantity: book.lots.reduce((sum, lot) => sum + lot.quantity, 0),
        open_pnl: 0,
        total_pnl: round2(book.realized),
        return_pct: book.buy_amount > 0 ? book.realized / book.buy_amount : null,
        win_rate: decided ? book.wins / decided : null,
        profit_loss_ratio:
          book.losses > 0 ? book.winSum / (book.lossSum / book.losses) : null,
        avg_holding_days: book.holdingQty > 0 ? book.holdingSum / book.holdingQty : null,
        max_drawdown_pct: null,
        first_trade_date: book.firstTradeDate,
        last_trade_date: book.lastTradeDate,
      };
    })
    .sort((a, b) => (b.total_pnl || 0) - (a.total_pnl || 0));
}

export function resolveSymbolStats(report) {
  const stored = report?.symbol_stats;
  if (Array.isArray(stored) && stored.length) {
    return stored;
  }
  return buildSymbolStatsFromTrades(report?.trades);
}

const UP_COLOR = "#d9363e";
const DOWN_COLOR = "#159a75";

export function valueColor(value) {
  const number = Number(value);
  if (
    value === null ||
    value === undefined ||
    Number.isNaN(number) ||
    number === 0
  ) {
    return undefined;
  }
  return { color: number > 0 ? UP_COLOR : DOWN_COLOR };
}

const detailTradeColumns = [
  { title: "日期", dataIndex: "trade_date", width: 110 },
  {
    title: "方向",
    dataIndex: "side",
    width: 80,
    render: (value) => (
      <Tag color={value === "buy" ? "red" : "green"}>
        {value === "buy" ? "买入" : "卖出"}
      </Tag>
    ),
  },
  { title: "数量", dataIndex: "quantity", width: 90 },
  { title: "价格", dataIndex: "price", width: 90 },
  {
    title: "成本",
    dataIndex: "cost",
    width: 90,
    render: (value) => (value === null || value === undefined ? "-" : num(value, 2)),
  },
  {
    title: "盈亏",
    dataIndex: "pnl",
    width: 110,
    render: (value) => (
      <span style={valueColor(value)}>
        {value === null || value === undefined ? "-" : formatMoney(value)}
      </span>
    ),
  },
  {
    title: "持有(日)",
    dataIndex: "holding_days",
    width: 90,
    render: (value) => (value === null || value === undefined ? "-" : value),
  },
  { title: "费用", dataIndex: "fee", width: 90, render: (value) => num(value, 2) },
  {
    title: "退出原因",
    dataIndex: "exit_reason",
    width: 100,
    render: (value) => (value ? EXIT_REASON_LABELS[value] || value : "-"),
  },
];

function StockDetailDrawer({ open, onClose, stat, trades, name, start, end }) {
  if (!stat) {
    return null;
  }
  const metrics = [
    ["已实现盈亏", formatMoney(stat.realized_pnl), stat.realized_pnl],
    ["收益率", pct(stat.return_pct), stat.return_pct],
    ["最大回撤", pct(stat.max_drawdown_pct), stat.max_drawdown_pct],
    [
      "胜率",
      stat.win_rate === null || stat.win_rate === undefined ? "-" : pct(stat.win_rate, 1),
      stat.win_rate,
    ],
    [
      "盈亏比",
      stat.profit_loss_ratio === null || stat.profit_loss_ratio === undefined
        ? "-"
        : num(stat.profit_loss_ratio, 2),
      0,
    ],
    [
      "平均持有",
      stat.avg_holding_days === null || stat.avg_holding_days === undefined
        ? "-"
        : `${num(stat.avg_holding_days, 1)} 日`,
      0,
    ],
    ["操作笔数", stat.trades, 0],
    ["期末持仓", stat.open_quantity ? `${stat.open_quantity} 股` : "已清仓", 0],
  ];
  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={1000}
      title={`${name || "名称加载中"}（${stat.symbol}）`}
      extra={
        <Tag color={stat.open_quantity ? "processing" : "success"}>
          {stat.open_quantity ? "持仓中" : "已清仓"}
        </Tag>
      }
    >
      <Space direction="vertical" size={16} style={{ width: "100%" }}>
        <Row gutter={[16, 16]}>
          {metrics.map(([title, value, source]) => (
            <Col key={title} xs={12} sm={8} lg={6}>
              <Statistic
                title={title}
                value={value}
                valueStyle={{ fontSize: 20, ...valueColor(source) }}
              />
            </Col>
          ))}
        </Row>
        <Card title="K 线交易记录" size="small">
          <StockKLineChart
            symbol={stat.symbol}
            period="day"
            adjust="raw"
            realtime={false}
            start={start}
            end={end}
            tradeMarkers={trades}
            showTradeCost
          />
        </Card>
        <Card title={`操作明细（${trades.length}）`} size="small">
          <Table
            size="small"
            rowKey={(record, index) => `${record.trade_date}-${record.side}-${index}`}
            dataSource={trades}
            columns={detailTradeColumns}
            pagination={{ defaultPageSize: 10, hideOnSinglePage: true }}
            locale={{ emptyText: <Empty description="该股没有成交记录" /> }}
            scroll={{ x: 900 }}
          />
        </Card>
      </Space>
    </Drawer>
  );
}

export const EXIT_REASON_LABELS = {
  rebalance: "调仓卖出",
  stop_loss: "止损",
  take_profit: "止盈",
  max_holding: "持有到期",
  donchian_exit: "跌破通道新低",
  ma_break: "跌破均线",
  box_break: "跌破箱底",
  climax_exit: "爆量滞涨止盈",
  trailing_stop: "跟踪止盈",
};

export function describeExitRules(rules) {
  if (!rules) {
    return "未启用（按调仓卖出）";
  }
  const parts = [];
  if (rules.stop_loss_mode === "candle_low") {
    parts.push(`结构性止损 前 ${rules.stop_lookback || 10} 根阳线低点`);
  } else if (rules.stop_loss_mode === "structure") {
    parts.push(`结构止损 前 ${rules.structure_lookback || 20} 日低点 − ATR 缓冲`);
  } else if (rules.stop_loss_mode === "atr") {
    parts.push(`ATR 止损 ${rules.atr_stop_mult || 2}×ATR${rules.atr_window || 14}`);
  } else if (rules.stop_loss_mode === "ma_break") {
    parts.push(`跌破 MA${rules.ma_break_window || 20} ${rules.ma_break_confirm_days || 1} 日确认`);
  } else if (rules.stop_loss_mode === "box_break") {
    parts.push(`跌破 ${rules.box_lookback || 20} 日箱底`);
  } else if (rules.stop_loss_mode === "donchian_10") {
    parts.push(`跌破 ${rules.donchian_window || 10} 日通道新低`);
  } else if (rules.stop_loss !== null && rules.stop_loss !== undefined) {
    parts.push(`止损 ${Number((rules.stop_loss * 100).toFixed(2))}%`);
  }
  if (rules.take_profit_r !== null && rules.take_profit_r !== undefined) {
    parts.push(`止盈 ${rules.take_profit_r}R`);
  }
  if (rules.trailing_take_profit === "ratchet") {
    parts.push("1R 保本 / 2R 吊灯跟踪");
  } else if (rules.trailing_take_profit === "breakeven") {
    parts.push("1R 保本");
  } else if (rules.trailing_take_profit === "atr") {
    parts.push(`ATR 吊灯跟踪 ${rules.trailing_atr_mult || 2}×ATR`);
  }
  if (rules.exit_stack?.length) {
    parts.push(`分层仲裁：${rules.exit_stack.join("/")}`);
  }
  if (rules.max_holding_days !== null && rules.max_holding_days !== undefined) {
    parts.push(`最长持有 ${rules.max_holding_days} 日`);
  }
  if (rules.cooldown_days) {
    parts.push(`冷却 ${rules.cooldown_days} 日`);
  }
  return parts.length ? parts.join(" · ") : "已启用";
}

export function formatExitReasons(reasons) {
  const entries = Object.entries(reasons || {}).filter(([, count]) => Number(count) > 0);
  if (!entries.length) {
    return "-";
  }
  return entries
    .map(([reason, count]) => `${EXIT_REASON_LABELS[reason] || reason} × ${count}`)
    .join(" · ");
}

function drawdownSeries(nav) {
  let peak = -Infinity;
  return nav.map((point) => {
    peak = Math.max(peak, Number(point.value));
    const drawdown = peak > 0 ? Number(point.value) / peak - 1 : 0;
    return [point.date, Number((drawdown * 100).toFixed(4))];
  });
}

function MetricsCards({ metrics }) {
  const items = [
    { title: "总收益", value: metrics.total_return, percent: true },
    { title: "基准收益", value: metrics.benchmark_return ?? "-", percent: true },
    { title: "超额收益", value: metrics.active_return ?? "-", percent: true },
    { title: "年化收益", value: metrics.annualized_return, percent: true },
    { title: "夏普", value: metrics.sharpe_ratio, digits: 3 },
    { title: "最大回撤", value: metrics.max_drawdown, percent: true },
    { title: "胜率", value: metrics.win_rate ?? "-", percent: true },
    { title: "盈亏比", value: metrics.profit_loss_ratio ?? "-", digits: 2 },
    { title: "期末资产", value: metrics.final_nav, digits: 2 },
    { title: "交易笔数", value: metrics.n_trades, digits: 0 },
  ];
  return (
    <div className="stat-grid">
      {items.map((item) => (
        <Card key={item.title}>
          <Statistic
            title={item.title}
            value={item.value ?? 0}
            precision={item.percent ? undefined : item.digits}
            formatter={item.percent ? (value) => pct(value) : undefined}
          />
        </Card>
      ))}
    </div>
  );
}

function ValidationPanel({ validation }) {
  if (!validation) {
    // 回测执行链路目前不产出 M2 验证报告，没有数据时不展示空面板，
    // 避免用户误以为“验证不通过”。
    return null;
  }
  const checks = Object.values(validation.checks || {});
  const m2Checks = validation.m2_checks || [];
  return (
    <Card
      title="验证九条结论"
      extra={
        validation.generated_at ? (
          <Typography.Text type="secondary">
            生成于 {validation.generated_at}
          </Typography.Text>
        ) : null
      }
    >
      <Table
        size="small"
        rowKey="key"
        pagination={false}
        dataSource={checks}
        columns={[
          { title: "条目", dataIndex: "title", width: 220 },
          {
            title: "结论",
            dataIndex: "status",
            width: 90,
            render: (value) => (
              <Tag color={CHECK_COLORS[value] || "default"}>{value}</Tag>
            ),
          },
          { title: "摘要", dataIndex: "summary" },
        ]}
        locale={{ emptyText: <Empty description="报告中没有验证条目" /> }}
      />
      {m2Checks.length > 0 ? (
        <div style={{ marginTop: 16 }}>
          <Typography.Title level={5}>M2 清单</Typography.Title>
          <Table
            size="small"
            rowKey="key"
            pagination={false}
            dataSource={m2Checks}
            columns={[
              { title: "条目", dataIndex: "title", width: 220 },
              {
                title: "通过",
                dataIndex: "passed",
                width: 90,
                render: (value) => (
                  <Tag color={value ? "success" : "error"}>
                    {value ? "pass" : "fail"}
                  </Tag>
                ),
              },
              { title: "摘要", dataIndex: "summary" },
            ]}
          />
        </div>
      ) : null}
    </Card>
  );
}

export function costReplayRequest(run) {
  const p = run?.params;
  if (!p?.cost_model?.version || run.status !== "done") return null;
  const request = {
    strategy_id: run.strategy_id, cost_source_run_id: run.run_id,
    start: p.start, end: p.end, initial_cash: p.initial_cash, deal: p.deal,
    rebalance: p.rebalance, confirm: true,
  };
  if (p.universe_index) request.universe_index = p.universe_index;
  else if (p.symbols?.length) request.symbols = p.symbols;
  else if (p.all_market) request.all_market = true;
  else return null;
  return request;
}

export default function BacktestPage() {
  const navigate = useNavigate();
  const { runId } = useParams();
  const [strategies, setStrategies] = useState([]);
  const [runs, setRuns] = useState([]);
  const [report, setReport] = useState(null);
  const [strategyFilter, setStrategyFilter] = useState();
  const [statusFilter, setStatusFilter] = useState();
  const [loadingRuns, setLoadingRuns] = useState(false);
  const [runsError, setRunsError] = useState(null);
  const [reportLoading, setReportLoading] = useState(false);
  const [reportError, setReportError] = useState(null);
  const [reportDownloading, setReportDownloading] = useState(null);
  const [replaying, setReplaying] = useState(false);
  const reportRequest = useRef(0);
  const [detailSymbol, setDetailSymbol] = useState(null);
  const [symbolNames, setSymbolNames] = useState({});
  const isDetail = Boolean(runId);

  const handleReport = async (kind) => {
    setReportDownloading(kind);
    const end = report?.run?.params?.end;
    try {
      await downloadPdf(`/api/reports/${kind}`, {
        params: end ? { date: end } : undefined,
      });
      message.success(`${kind === "weekly" ? "周报" : "月报"}已开始下载`);
    } catch (error) {
      message.error(`报表生成失败：${errorText(error)}`);
    } finally {
      setReportDownloading(null);
    }
  };

  const loadReport = useCallback(async (targetRunId, { silent = false } = {}) => {
    const requestId = ++reportRequest.current;
    if (!silent) {
      setReportLoading(true);
      setReportError(null);
    }
    try {
      const payload = await api.get(`/api/backtest/${targetRunId}/report`);
      if (requestId !== reportRequest.current) {
        return null;
      }
      const trades = (payload.trades || []).map((row, index) => ({
        ...row,
        key: `${row.trade_date}-${row.symbol}-${row.side}-${index}`,
      }));
      setReport({ ...payload, trades });
      setReportError(null);
      return payload;
    } catch (error) {
      if (requestId === reportRequest.current) {
        setReportError(errorText(error));
      }
      return null;
    } finally {
      if (requestId === reportRequest.current) {
        setReportLoading(false);
      }
    }
  }, []);

  const loadRuns = useCallback(async ({ silent = false } = {}) => {
    if (!silent) {
      setLoadingRuns(true);
      setRunsError(null);
    }
    try {
      const payload = await api.get("/api/backtest/runs", { limit: 200 });
      setRuns(payload.runs || []);
      setRunsError(null);
      return payload.runs || [];
    } catch (error) {
      setRunsError(errorText(error));
      return [];
    } finally {
      if (!silent) {
        setLoadingRuns(false);
      }
    }
  }, []);

  useEffect(() => {
    api
      .get("/api/strategies")
      .then((rows) => setStrategies(rows || []))
      .catch((error) => message.error(`加载策略失败：${errorText(error)}`));
  }, []);

  useEffect(() => {
    if (!isDetail) {
      loadRuns();
    }
  }, [isDetail, loadRuns]);

  useEffect(() => {
    if (!runId) {
      return undefined;
    }
    setReport(null);
    setDetailSymbol(null);
    loadReport(runId);
    return () => {
      reportRequest.current += 1;
    };
  }, [loadReport, runId]);

  const running = runs.some((run) => run.status === "running");

  useEffect(() => {
    if (isDetail || !running) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      loadRuns({ silent: true });
    }, 2500);
    return () => window.clearInterval(timer);
  }, [isDetail, loadRuns, running]);

  const reportRunning = report?.run?.status === "running";

  useEffect(() => {
    if (!runId || !reportRunning) {
      return undefined;
    }
    const timer = window.setInterval(() => {
      loadReport(runId, { silent: true });
    }, 2500);
    return () => window.clearInterval(timer);
  }, [loadReport, reportRunning, runId]);

  const symbolStats = useMemo(() => resolveSymbolStats(report), [report]);
  const stockSymbols = useMemo(
    () => symbolStats.map((item) => item.symbol),
    [symbolStats]
  );
  const stockSymbolKey = stockSymbols.join(",");

  useEffect(() => {
    if (!stockSymbols.length) return undefined;
    let cancelled = false;
    Promise.all(
      stockSymbols.map((symbol) =>
        api
          .get("/api/symbols/search", { q: symbol, limit: 10 })
          .then((rows) => [symbol, (rows || []).find((row) => row.symbol === symbol)?.name || ""])
          .catch(() => [symbol, ""])
      )
    ).then((entries) => {
      if (!cancelled) setSymbolNames(Object.fromEntries(entries));
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stockSymbolKey]);

  const detailStat = useMemo(
    () => symbolStats.find((item) => item.symbol === detailSymbol) || null,
    [detailSymbol, symbolStats]
  );

  const detailTrades = useMemo(
    () =>
      detailSymbol
        ? (report?.trades || []).filter((trade) => trade.symbol === detailSymbol)
        : [],
    [detailSymbol, report]
  );

  const navOption = useMemo(() => {
    const nav = report?.nav ?? [];
    if (nav.length === 0) {
      return null;
    }
    // nav 存的是账户总资产（元）；曲线按首日归一为净值，避免百万起点造成误读。
    const base = Number(nav[0].value) || 0;
    const normalized = (value) => (base > 0 ? Number(value) / base : 0);
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 56, right: 20, top: 30, bottom: 40 },
      xAxis: { type: "category", data: nav.map((point) => point.date) },
      yAxis: { type: "value", scale: true, name: "净值" },
      dataZoom: [{ type: "inside" }, { type: "slider", height: 18, bottom: 8 }],
      series: [
        {
          name: "组合净值",
          type: "line",
          showSymbol: false,
          smooth: true,
          data: nav.map((point) => normalized(point.value)),
          itemStyle: { color: "#2f6fed" },
          areaStyle: { opacity: 0.12 },
        },
      ],
    };
  }, [report]);

  const drawdownOption = useMemo(() => {
    const nav = report?.nav ?? [];
    if (nav.length === 0) {
      return null;
    }
    const series = drawdownSeries(nav);
    return {
      tooltip: {
        trigger: "axis",
        valueFormatter: (value) => `${Number(value).toFixed(2)}%`,
      },
      grid: { left: 56, right: 20, top: 30, bottom: 40 },
      xAxis: { type: "category", data: series.map((item) => item[0]) },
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
          data: series.map((item) => item[1]),
          itemStyle: { color: "#d4380d" },
          areaStyle: { opacity: 0.2 },
        },
      ],
    };
  }, [report]);

  const filteredRuns = useMemo(
    () => filterBacktestRuns(runs, { strategyId: strategyFilter, status: statusFilter }),
    [runs, statusFilter, strategyFilter]
  );

  const openRun = (record) => navigate(`/backtest/${record.run_id}`);

  const runColumns = [
    { title: "Run", dataIndex: "run_id", width: 80, render: (value) => `#${value}` },
    {
      title: "策略",
      dataIndex: "strategy_name",
      width: 220,
      render: (value, record) => (
        <Button type="link" style={{ padding: 0 }} onClick={() => openRun(record)}>
          {value || `策略 ${record.strategy_id}`}
        </Button>
      ),
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 90,
      render: (value) => (
        <Tag color={STATUS_COLORS[value] || "default"}>{STATUS_LABELS[value] || value}</Tag>
      ),
    },
    {
      title: "回测区间",
      dataIndex: "params",
      width: 205,
      render: (params) =>
        params?.start && params?.end ? `${params.start} ~ ${params.end}` : "-",
    },
    {
      title: "调仓",
      dataIndex: ["params", "rebalance"],
      width: 80,
      render: (value) => REBALANCE_OPTIONS.find((item) => item.value === value)?.label || value || "-",
    },
    {
      title: "总收益",
      dataIndex: ["metrics", "total_return"],
      width: 100,
      render: (value) => pct(value),
    },
    {
      title: "年化收益",
      dataIndex: ["metrics", "annualized_return"],
      width: 100,
      render: (value) => pct(value),
    },
    {
      title: "最大回撤",
      dataIndex: ["metrics", "max_drawdown"],
      width: 100,
      render: (value) => pct(value),
    },
    {
      title: "夏普",
      dataIndex: ["metrics", "sharpe_ratio"],
      width: 85,
      render: (value) => num(value, 3),
    },
    {
      title: "成交笔数",
      dataIndex: ["metrics", "n_trades"],
      width: 100,
      render: (value, record) => num(value ?? record.metrics?.fills, 0),
    },
    {
      title: "创建时间",
      dataIndex: "created_at",
      width: 155,
      render: (value) => (value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "-"),
    },
    {
      title: "操作",
      key: "action",
      fixed: "right",
      width: 100,
      render: (_, record) => (
        <Button type="link" size="small" onClick={() => openRun(record)}>
          查看详情
        </Button>
      ),
    },
  ];

  const tradeColumns = [
    { title: "日期", dataIndex: "trade_date", width: 110 },
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value) => <StockLink symbol={value} />,
    },
    { title: "方向", dataIndex: "side", width: 70 },
    { title: "数量", dataIndex: "quantity", width: 90 },
    { title: "价格", dataIndex: "price", width: 100 },
    { title: "费用", dataIndex: "fee", width: 100 },
    {
      title: "盈亏",
      dataIndex: "pnl",
      width: 110,
      render: (value) => (
        <span style={valueColor(value)}>
          {value === null || value === undefined ? "-" : formatMoney(value)}
        </span>
      ),
    },
    {
      title: "退出原因",
      dataIndex: "exit_reason",
      width: 110,
      render: (value) => (value ? EXIT_REASON_LABELS[value] || value : "-"),
    },
  ];

  const symbolStatColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 200,
      render: (value) => (symbolNames[value] ? `${symbolNames[value]}（${value}）` : value),
    },
    {
      title: "操作笔数",
      dataIndex: "trades",
      width: 100,
      sorter: (a, b) => a.trades - b.trades,
    },
    {
      title: "已实现盈亏",
      dataIndex: "realized_pnl",
      width: 130,
      defaultSortOrder: "descend",
      sorter: (a, b) => (a.realized_pnl ?? 0) - (b.realized_pnl ?? 0),
      render: (value) => (
        <span style={valueColor(value)}>{formatMoney(value)}</span>
      ),
    },
    {
      title: "收益率",
      dataIndex: "return_pct",
      width: 100,
      sorter: (a, b) => (a.return_pct ?? 0) - (b.return_pct ?? 0),
      render: (value) => <span style={valueColor(value)}>{pct(value)}</span>,
    },
    {
      title: "最大回撤",
      dataIndex: "max_drawdown_pct",
      width: 100,
      sorter: (a, b) => (a.max_drawdown_pct ?? 0) - (b.max_drawdown_pct ?? 0),
      render: (value) => pct(value),
    },
    {
      title: "胜率",
      dataIndex: "win_rate",
      width: 90,
      sorter: (a, b) => (a.win_rate ?? 0) - (b.win_rate ?? 0),
      render: (value) =>
        value === null || value === undefined ? "-" : pct(value, 1),
    },
    {
      title: "盈亏比",
      dataIndex: "profit_loss_ratio",
      width: 90,
      sorter: (a, b) => (a.profit_loss_ratio ?? 0) - (b.profit_loss_ratio ?? 0),
      render: (value) =>
        value === null || value === undefined ? "-" : num(value, 2),
    },
    {
      title: "平均持有",
      dataIndex: "avg_holding_days",
      width: 100,
      sorter: (a, b) => (a.avg_holding_days ?? 0) - (b.avg_holding_days ?? 0),
      render: (value) =>
        value === null || value === undefined ? "-" : `${num(value, 1)} 日`,
    },
    {
      title: "状态",
      dataIndex: "open_quantity",
      width: 90,
      render: (value) => (
        <Tag color={value ? "processing" : "success"}>
          {value ? "持仓中" : "已清仓"}
        </Tag>
      ),
    },
    {
      title: "操作",
      key: "action",
      width: 100,
      render: (_, record) => (
        <Button type="link" size="small" onClick={() => setDetailSymbol(record.symbol)}>
          查看详情
        </Button>
      ),
    },
  ];

  const metrics = report?.metrics || {};
  const run = report?.run;
  const replayRequest = costReplayRequest(run);
  const replayCosts = async () => {
    if (!replayRequest || replaying) return;
    setReplaying(true);
    try {
      const result = await api.post("/api/backtest/run", replayRequest);
      if (result.run_id) navigate(`/backtest/${result.run_id}`);
      else {
        message.success(`已提交回测任务 #${result.task_id}`);
        navigate("/tasks");
      }
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setReplaying(false);
    }
  };

  if (!isDetail) {
    return (
      <div className="page-stack">
        {strategies.length === 0 ? (
          <Alert
            type="info"
            showIcon
            message="还没有策略"
            description="先到「策略配置」创建并保存策略，再提交回测。"
          />
        ) : null}

        <Card
          title="回测记录"
          extra={
            <Space wrap>
              <Button
                type="primary"
                icon={<PlusOutlined />}
                onClick={() => {
                  const targetStrategy =
                    strategyFilter ||
                    strategies.find((row) => row.status === "active")?.strategy_id ||
                    strategies[0]?.strategy_id;
                  navigate(
                    `/workbench?template=strategy_backtest${targetStrategy ? `&strategy=${targetStrategy}` : ""}`
                  );
                }}
                disabled={strategies.length === 0}
              >
                新建回测
              </Button>
              <Button onClick={() => loadRuns()} loading={loadingRuns}>
                刷新
              </Button>
            </Space>
          }
        >
          <Space wrap style={{ marginBottom: 16 }}>
            <Select
              allowClear
              placeholder="全部策略"
              style={{ width: 260 }}
              value={strategyFilter}
              onChange={setStrategyFilter}
              options={strategies.map((row) => ({
                value: row.strategy_id,
                label: row.name,
              }))}
            />
            <Select
              allowClear
              placeholder="全部状态"
              style={{ width: 140 }}
              value={statusFilter}
              onChange={setStatusFilter}
              options={STATUS_OPTIONS}
            />
            <Typography.Text type="secondary">展示最近 200 条记录</Typography.Text>
          </Space>
          {runsError ? (
            <Alert
              type="error"
              showIcon
              message="加载回测记录失败"
              description={runsError}
              action={<Button onClick={() => loadRuns()}>重试</Button>}
              style={{ marginBottom: 16 }}
            />
          ) : null}
          <Table
            size="small"
            rowKey="run_id"
            loading={loadingRuns}
            dataSource={filteredRuns}
            columns={runColumns}
            scroll={{ x: 1500 }}
            pagination={{
              defaultPageSize: 10,
              showSizeChanger: false,
              showTotal: (total) => `共 ${total} 条`,
            }}
            locale={{
              emptyText: (
                <Empty description={runs.length === 0 ? "尚无回测记录" : "当前筛选条件下无记录"} />
              ),
            }}
          />
        </Card>

      </div>
    );
  }

  return (
    <div className="page-stack">
      <div>
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/backtest")}>
          返回回测列表
        </Button>
      </div>
      {reportError ? (
        <Alert
          type="error"
          showIcon
          message={`加载回测 #${runId} 失败`}
          description={reportError}
          action={<Button onClick={() => loadReport(runId)}>重试</Button>}
        />
      ) : null}
      {reportLoading && !report ? (
        <Card>
          <Spin style={{ display: "block", padding: 48, textAlign: "center" }} />
        </Card>
      ) : null}
      {run?.status === "running" ? (
        <Alert
          type="info"
          showIcon
          message={`回测 #${run.run_id} 正在执行`}
          description="页面会自动刷新，完成后展示绩效指标、净值曲线和成交明细。"
        />
      ) : null}
      {run?.status === "failed" ? (
        <Alert
          type="error"
          showIcon
          message={`回测 #${run.run_id} 失败`}
          description={run.error || "后台执行异常，请查看服务日志"}
        />
      ) : null}
      {run?.status === "cancelled" ? (
        <Alert
          type="warning"
          showIcon
          message={`回测 #${run.run_id} 已取消`}
          description={run.error || "运行在安全边界被取消，结果未落盘。"}
        />
      ) : null}

      {report && run?.status === "done" ? (
        <>
          <Card
            title={`回测报告 #${run?.run_id ?? ""}`}
            extra={
              <Space wrap>
                <Tag color={STATUS_COLORS[run?.status] || "default"}>
                  {STATUS_LABELS[run?.status] || run?.status}
                </Tag>
                <Typography.Text type="secondary">
                  {run?.params?.start} ~ {run?.params?.end} ·{" "}
                  {run?.params?.rebalance || "-"} 调仓
                </Typography.Text>
                <Button
                  size="small"
                  icon={<DownloadOutlined />}
                  loading={reportDownloading === "weekly"}
                  onClick={() => handleReport("weekly")}
                >
                  周报 PDF
                </Button>
                <Button
                  size="small"
                  icon={<DownloadOutlined />}
                  loading={reportDownloading === "monthly"}
                  onClick={() => handleReport("monthly")}
                >
                  月报 PDF
                </Button>
                <LineageModal strategyId={run?.strategy_id} />
              </Space>
            }
          >
            <Descriptions size="small" column={{ xs: 1, md: 2, xl: 4 }}>
              <Descriptions.Item label="策略">{run?.strategy_name || "-"}</Descriptions.Item>
              <Descriptions.Item label="成本版本" span={2}>
                {run.params?.cost_model?.version ? (
                  <Space wrap>
                    <Typography.Text code copyable={{ text: run.params.cost_model.version }}>
                      {run.params.cost_model.version.slice(0, 12)}
                    </Typography.Text>
                    {run.params.cost_source_run_id && <Tag>引用回测 #{run.params.cost_source_run_id}</Tag>}
                    {replayRequest && <Popconfirm
                      title={`按原成本重跑${replayRequest.all_market ? "全市场" : ""}回测？`}
                      description="沿用原策略版本、区间、股票池和费用规则。行情及因子数据更新可能改变结果。"
                      onConfirm={replayCosts} okText="提交" cancelText="取消"
                    >
                      <Button size="small" loading={replaying}>按原成本重跑</Button>
                    </Popconfirm>}
                  </Space>
                ) : "旧记录无成本快照，无法按原成本重跑"}
              </Descriptions.Item>
              {run?.params?.cost_budget && (
                <Descriptions.Item label="全换仓年化成本预估" span={2}>
                  <Space wrap>
                    <progress
                      aria-label="年化成本预算使用量"
                      max={run.params.cost_budget.limit}
                      value={run.params.cost_budget.estimate}
                    />
                    {pct(run.params.cost_budget.estimate)} / {pct(run.params.cost_budget.limit)}
                    {run.params.cost_budget.exceeded && <Tag color="warning">超预算</Tag>}
                  </Space>
                </Descriptions.Item>
              )}
              <Descriptions.Item label="成交价">
                {run?.params?.deal || "-"}
              </Descriptions.Item>
              <Descriptions.Item label="退出规则">
                {describeExitRules(report?.exit_rules)}
              </Descriptions.Item>
              <Descriptions.Item label="退出原因">
                {formatExitReasons(report?.exit_reasons)}
              </Descriptions.Item>
              <Descriptions.Item label="调仓次数">
                {metrics.n_rebalances ?? "-"}
              </Descriptions.Item>
              <Descriptions.Item label="信号日">
                {metrics.n_signal_days ?? "-"}
              </Descriptions.Item>
              <Descriptions.Item label="成交笔数">
                {metrics.fills ?? "-"}
              </Descriptions.Item>
              <Descriptions.Item label="信号数">
                {metrics.n_signals ?? "-"}
              </Descriptions.Item>
              <Descriptions.Item label="被拦截">
                {metrics.blocked ? JSON.stringify(metrics.blocked) : "-"}
              </Descriptions.Item>
              <Descriptions.Item label="结果文件">
                <Typography.Text ellipsis style={{ maxWidth: 280 }}>
                  {run?.result_path || "-"}
                </Typography.Text>
              </Descriptions.Item>
            </Descriptions>
          </Card>

          <MetricsCards metrics={metrics} />

          <Row gutter={[16, 16]}>
            <Col xs={24} xl={12}>
              <Card title="组合净值">
                {navOption ? (
                  <EChart option={navOption} height={320} />
                ) : (
                  <Empty description="报告中没有净值曲线" />
                )}
              </Card>
            </Col>
            <Col xs={24} xl={12}>
              <Card title="回撤曲线">
                {drawdownOption ? (
                  <EChart option={drawdownOption} height={320} />
                ) : (
                  <Empty description="报告中没有净值曲线" />
                )}
              </Card>
            </Col>
          </Row>

          <ValidationPanel validation={report.validation} />

          <Card
            title={`个股盈亏（${symbolStats.length}）`}
            extra={
              <Typography.Text type="secondary">
                点击行查看该股 K 线与操作明细
              </Typography.Text>
            }
          >
            <Table
              size="small"
              rowKey="symbol"
              dataSource={symbolStats}
              columns={symbolStatColumns}
              onRow={(record) => ({
                onClick: () => setDetailSymbol(record.symbol),
                style: { cursor: "pointer" },
              })}
              pagination={
                symbolStats.length > 20
                  ? { defaultPageSize: 20, showSizeChanger: false }
                  : false
              }
              scroll={{ x: 1200 }}
              locale={{ emptyText: <Empty description="报告中没有成交流水" /> }}
            />
          </Card>

          <Card title={`成交明细（${(report.trades || []).length}）`}>
            <Table
              size="small"
              rowKey="key"
              dataSource={report.trades || []}
              columns={tradeColumns}
              pagination={{ defaultPageSize: 12, showSizeChanger: false }}
              locale={{ emptyText: <Empty description="报告中没有成交记录" /> }}
            />
          </Card>

          <StockDetailDrawer
            open={Boolean(detailStat)}
            onClose={() => setDetailSymbol(null)}
            stat={detailStat}
            trades={detailTrades}
            name={detailStat ? symbolNames[detailStat.symbol] : ""}
            start={run?.params?.start}
            end={run?.params?.end}
          />
        </>
      ) : null}
    </div>
  );
}
