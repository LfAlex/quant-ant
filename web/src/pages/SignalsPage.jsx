import { useEffect, useMemo, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Button,
  Card,
  Col,
  DatePicker,
  Dropdown,
  Empty,
  Row,
  Segmented,
  Select,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import EChart from "../components/EChart.jsx";import MarketVolumePanel from "../components/MarketVolumePanel.jsx";
import StockLink from "../components/StockLink.jsx";
import StockSearch from "../components/StockSearch.jsx";
import StockKLineChart from "../components/StockKLineChart.jsx";
import { IntradayChart } from "./StockDetailPage.jsx";
import { api, compactParams, errorText } from "../api.js";

const TAG_COLORS = {
  涨停: "red",
  炸板: "volcano",
  连板: "purple",
  龙虎榜: "gold",
  情绪: "magenta",
  动量: "blue",
  价值: "green",
  质量: "cyan",
  资金: "geekblue",
};

const HIT_COLORS = {
  hit: "success",
  miss: "error",
  pending: "default",
  no_entry: "warning",
  no_data: "default",
};

const MARKET_INDEXES = [
  { symbol: "000001.SH", name: "上证指数" },
  { symbol: "399001.SZ", name: "深证成指" },
  { symbol: "000688.SH", name: "科创50" },
  { symbol: "399006.SZ", name: "创业板指" },
  { symbol: "899050.BJ", name: "北证50" },
];

// 用模块级常量保持引用稳定，避免每次渲染都重建图表指标
const INDEX_INDICATORS = {
  ma: true, boll: false, volume: true, macd: true, kdj: false, rsi: false,
};

const INDEX_PERIODS = [
  { value: "intraday", label: "分时" },
  { value: "day", label: "日 K" },
  { value: "week", label: "周 K" },
  { value: "month", label: "月 K" },
  { value: "year", label: "年 K" },
];

const MINUTE_PERIODS = ["1", "5", "10", "15", "30", "60"];

function MarketIndexPanel({ embedded = false }) {
  const [symbol, setSymbol] = useState(MARKET_INDEXES[0].symbol);
  const [period, setPeriod] = useState("day");
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const minute = MINUTE_PERIODS.includes(period);

  useEffect(() => {
    if (period !== "intraday") return undefined;
    let cancelled = false;
    setLoading(true);
    setError(null);
    api.get(`/api/stocks/${encodeURIComponent(symbol)}/intraday`)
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
  }, [period, symbol]);

  const content = (
    <>
      {/* 先选指数，再选周期：指数决定了数据可用范围，顺序不能反 */}
      <Tabs
        activeKey={symbol}
        onChange={setSymbol}
        items={MARKET_INDEXES.map((item) => ({ key: item.symbol, label: item.name }))}
      />
      <Space wrap style={{ marginBottom: 12 }}>
        <Segmented
          value={minute ? "" : period}
          onChange={setPeriod}
          options={INDEX_PERIODS}
        />
        <Dropdown
          trigger={["hover"]}
          menu={{
            items: MINUTE_PERIODS.map((value) => ({ key: value, label: `${value} 分钟` })),
            selectedKeys: minute ? [period] : [],
            onClick: ({ key }) => setPeriod(key),
          }}
        >
          <Button type={minute ? "primary" : "default"}>
            {minute ? `${period} 分钟` : "分钟 K"}
          </Button>
        </Dropdown>
      </Space>
      {period === "intraday" ? (
        <IntradayChart payload={payload} loading={loading} error={error} />
      ) : (
        <StockKLineChart
          symbol={symbol}
          period={period}
          adjust="raw"
          realtime={false}
          indicators={INDEX_INDICATORS}
        />
      )}
    </>
  );
  return embedded ? <div>{content}</div> : <Card title="大盘指数">{content}</Card>;
}

// 大盘指数 / 市场量能共用一个大容器：两个面板始终挂载（进入页面即并发预加载），
// 切换只改 CSS 可见性 —— 不卸载组件、不重发请求，也不用 display:none 让图表拿到 0 尺寸。
export function MarketBoard() {
  const [tab, setTab] = useState("index");
  return (
    <Card className="market-switcher">
      <div className="market-switcher-head">
        <Segmented
          value={tab}
          onChange={setTab}
          options={[
            { label: "大盘指数", value: "index" },
            { label: "市场量能", value: "volume" },
          ]}
        />
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          两个模块默认同时加载，切换无需等待
        </Typography.Text>
      </div>
      <div className="market-pane-stack">
        <div className={`market-pane ${tab === "index" ? "is-active" : ""}`}>
          <MarketIndexPanel embedded />
        </div>
        <div className={`market-pane ${tab === "volume" ? "is-active" : ""}`}>
          <MarketVolumePanel embedded />
        </div>
      </div>
    </Card>
  );
}

function pct(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(2)}%`;
}

function HitCell({ hit }) {
  const horizons = hit?.hit_summary?.horizons;
  if (!horizons) {
    return <Typography.Text type="secondary">未回填</Typography.Text>;
  }
  return (
    <div className="tag-list">
      {Object.entries(horizons).map(([days, item]) => (
        <Tag key={days} color={HIT_COLORS[item.status] || "default"}>
          {days}日 {item.status}
          {item.excess !== null && item.excess !== undefined
            ? ` ${pct(item.excess)}`
            : ""}
        </Tag>
      ))}
    </div>
  );
}

function ConfirmCell({ item }) {
  if (!item) {
    return <Typography.Text type="secondary">—</Typography.Text>;
  }
  const conditions = item.conditions || {};
  const stats = item.stats || {};
  const realized = item.realized;
  const gap = conditions.open_gap_range;
  if (realized) {
    return (
      <Space direction="vertical" size={0}>
        <Tag color={realized.passed ? "success" : "default"}>
          {realized.passed ? "确认" : "放弃"}
        </Tag>
        <Typography.Text type="secondary">
          次日 {pct(realized.next_return)} · {realized.hit ? "命中" : "未中"}
        </Typography.Text>
      </Space>
    );
  }
  return (
    <Space direction="vertical" size={0}>
      <Tag color="processing">待确认</Tag>
      <Typography.Text type="secondary">
        跳空 {pct(gap?.[0])} ~ {pct(gap?.[1])} · 量比 ≥{" "}
        {conditions.money_rate_min ?? "-"}
      </Typography.Text>
      <Typography.Text type="secondary">
        历史胜率 {pct(stats.hit_rate)} (n={stats.sample_n ?? "-"})
      </Typography.Text>
    </Space>
  );
}

export default function SignalsPage() {
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const symbolParam = searchParams.get("symbol");
  const [strategies, setStrategies] = useState([]);
  const [strategyId, setStrategyId] = useState(null);
  const [tradeDate, setTradeDate] = useState(null);
  const [payload, setPayload] = useState(null);
  const [hitTracking, setHitTracking] = useState(null);
  const [confirms, setConfirms] = useState({});
  const [confirmSummary, setConfirmSummary] = useState(null);
  const [selectedSymbol, setSelectedSymbol] = useState(() => symbolParam);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api
      .get("/api/strategies")
      .then((rows) => {
        if (cancelled) {
          return;
        }
        setStrategies(rows);
      })
      .catch((error) => message.error(`加载策略失败：${errorText(error)}`));
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    const dateParam = tradeDate ? tradeDate.format("YYYY-MM-DD") : undefined;
    Promise.all([
      api.get("/api/signals", compactParams({ strategy_id: strategyId, date: dateParam })),
      strategyId
        ? api.get("/api/signals/hit-tracking", { strategy_id: strategyId })
        : Promise.resolve(null),
    ])
      .then(([signalsPayload, tracking]) => {
        if (cancelled) {
          return;
        }
        setPayload(signalsPayload);
        // 未指定日期时后端返回最近有数据的交易日，把它回填到日期条件里，口径可见。
        if (signalsPayload.trade_date) {
          setTradeDate((previous) => previous || dayjs(signalsPayload.trade_date));
        }
        setHitTracking(tracking);
        setSelectedSymbol((previous) => {
          if (symbolParam && signalsPayload.signals.some((row) => row.symbol === symbolParam)) {
            return symbolParam;
          }
          if (previous && signalsPayload.signals.some((row) => row.symbol === previous)) {
            return previous;
          }
          return signalsPayload.signals[0]?.symbol ?? null;
        });
      })
      .catch((error) => {
        if (!cancelled) {
          message.error(`加载榜单失败：${errorText(error)}`);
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
  }, [strategyId, tradeDate]);

  const signals = payload?.signals ?? [];
  const selected = useMemo(
    () => signals.find((row) => row.symbol === selectedSymbol) ?? null,
    [signals, selectedSymbol]
  );

  useEffect(() => {
    const day = payload?.trade_date;
    if (!day || !payload?.strategy_id) {
      setConfirms({});
      setConfirmSummary(null);
      return undefined;
    }
    let cancelled = false;
    api
      .get(`/api/confirm/${day}`, { strategy_id: payload.strategy_id })
      .then((data) => {
        if (cancelled) {
          return;
        }
        setConfirms(
          Object.fromEntries((data.items || []).map((item) => [item.symbol, item]))
        );
        setConfirmSummary(data.summary || null);
      })
      .catch(() => {
        if (!cancelled) {
          setConfirms({});
          setConfirmSummary(null);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [payload?.trade_date, payload?.strategy_id]);

  const radarOption = useMemo(() => {
    if (!selected) {
      return null;
    }
    const entries = Object.entries(selected.factor_contributions || {});
    if (entries.length === 0) {
      return null;
    }
    const values = entries.map(([, value]) => Number(value) || 0);
    const maxAbs = Math.max(...values.map((value) => Math.abs(value)), 0.01) * 1.2;
    const minValue = Math.min(0, ...values) * 1.2;
    return {
      tooltip: {},
      radar: {
        radius: "66%",
        indicator: entries.map(([name]) => ({ name, max: maxAbs, min: minValue })),
        axisName: { color: "#5b6478", fontSize: 11 },
      },
      series: [
        {
          type: "radar",
          data: [{ value: values, name: selected.symbol }],
          areaStyle: { opacity: 0.25 },
          lineStyle: { width: 2 },
          symbolSize: 5,
        },
      ],
    };
  }, [selected]);

  const strategyColumns = [
    { title: "#", dataIndex: "rank", width: 56 },
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value, record) => <StockLink symbol={value} name={record.name} />,
    },
    {
      title: "分数",
      dataIndex: "score",
      width: 96,
      render: (value) => Number(value).toFixed(4),
      sorter: (a, b) => a.score - b.score,
    },
    {
      title: "权重",
      dataIndex: "weight",
      width: 90,
      render: (value) => pct(value),
    },
    {
      title: "入选原因",
      dataIndex: "reason_codes",
      render: (codes) => (
        <div className="tag-list">
          {(codes || []).map((code) => (
            <Tag key={code} color={TAG_COLORS[code] || "blue"}>
              {code}
            </Tag>
          ))}
        </div>
      ),
    },
    {
      title: "次日确认",
      key: "confirm",
      width: 240,
      render: (_, record) => <ConfirmCell item={confirms[record.symbol]} />,
    },
    {
      title: "事后胜率",
      dataIndex: "hit",
      width: 250,
      render: (hit) => <HitCell hit={hit} />,
    },
  ];

  const allStockColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value, record) => <StockLink symbol={value} name={record.name} />,
    },
    { title: "板块", dataIndex: "board", width: 110, render: (value) => value || "-" },
    {
      title: "概念题材",
      dataIndex: "concepts",
      render: (values) => values?.length ? (
        <div className="tag-list">
          {values.map((value) => <Tag key={value} color="blue">{value}</Tag>)}
        </div>
      ) : <Typography.Text type="secondary">暂无归属</Typography.Text>,
    },
    {
      title: "主力净流入",
      dataIndex: "main_net_amount",
      width: 140,
      render: (value) => value === null || value === undefined
        ? "-"
        : `${(Number(value) / 1e8).toFixed(2)} 亿`,
      sorter: (a, b) => (a.main_net_amount ?? 0) - (b.main_net_amount ?? 0),
    },
  ];
  const columns = strategyId ? strategyColumns : allStockColumns;

  const trackingColumns = [
    {
      title: "持有窗",
      dataIndex: "horizon",
      render: (value) => `${value} 日`,
    },
    { title: "样本", dataIndex: "n_tracked" },
    {
      title: "命中率",
      dataIndex: "hit_rate",
      render: (value) => pct(value),
    },
    {
      title: "平均超额",
      dataIndex: "avg_excess",
      render: (value) => pct(value),
    },
  ];

  return (
    <div className="page-stack">
      <Card>
        <div className="toolbar">
          <StockSearch
            width={320}
            onSelect={(hit) => navigate(`/stocks/${encodeURIComponent(hit.symbol)}`)}
          />
          <Select
            style={{ minWidth: 280 }}
            placeholder="全部个股（不选策略）"
            value={strategyId ?? undefined}
            onChange={setStrategyId}
            allowClear
            options={strategies.map((row) => ({
              value: row.strategy_id,
              label: `${row.name} v${row.version} · ${row.status}`,
            }))}
            notFoundContent={<Empty description="尚无策略，请到配置台创建" />}
          />
          <DatePicker
            value={tradeDate}
            onChange={setTradeDate}
            placeholder="榜单日（默认最新）"
            allowClear
          />
          <Typography.Text type="secondary">
            {payload?.trade_date ? `榜单日 ${payload.trade_date}` : "暂无榜单"}
          </Typography.Text>
        </div>
      </Card>

      <MarketBoard />

      <div className="stat-grid">
        <Card>
          <Statistic title={strategyId ? "入榜股票" : "全部个股"} value={signals.length} suffix="只" />
        </Card>
        <Card>
          <Statistic
            title="市场涨停"
            value={payload?.market_summary?.limit_up ?? 0}
            suffix="家"
          />
        </Card>
        <Card>
          <Statistic
            title="炸板"
            value={payload?.market_summary?.limit_break ?? 0}
            suffix="家"
          />
        </Card>
        <Card>
          <Statistic
            title="已回填胜率样本"
            value={(hitTracking?.summary || []).reduce(
              (total, row) => total + (row.n_tracked || 0),
              0
            )}
            suffix="条"
          />
        </Card>
        <Card>
          <Statistic
            title="次日条件胜率"
            value={
              confirmSummary?.condition_hit_rate === null ||
              confirmSummary?.condition_hit_rate === undefined
                ? "-"
                : (confirmSummary.condition_hit_rate * 100).toFixed(1)
            }
            suffix="%"
          />
        </Card>
      </div>

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={strategyId ? 15 : 24}>
          <Card
            title={strategyId ? "选股榜单" : "全部个股"}
            extra={
              <Typography.Text type="secondary">
                {strategyId
                  ? (selected ? `已选 ${selected.name} ${selected.symbol}` : "点击行查看因子贡献")
                  : `共 ${signals.length} 只`}
              </Typography.Text>
            }
          >
            <Table
              size="middle"
              rowKey="symbol"
              loading={loading}
              dataSource={signals}
              columns={columns}
              pagination={{ defaultPageSize: 20, showSizeChanger: false }}
              onRow={(record) => ({
                onClick: () => setSelectedSymbol(record.symbol),
                style: {
                  cursor: "pointer",
                  background:
                    record.symbol === selectedSymbol ? "rgba(47, 111, 237, 0.06)" : undefined,
                },
              })}
              locale={{ emptyText: <Empty description="尚无榜单数据" /> }}
            />
          </Card>
        </Col>
        {strategyId ? (
        <Col xs={24} xl={9}>
          <Card title="因子贡献雷达">
            {radarOption ? (
              <EChart option={radarOption} height={300} />
            ) : (
              <Empty description="选择一只股票查看雷达" />
            )}
            {selected && strategyId ? (
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <StockLink symbol={selected.symbol} name={selected.name} />
                <Typography.Text type="secondary">
                  综合分 {Number(selected.score).toFixed(4)} · 权重 {pct(selected.weight)}
                </Typography.Text>
                {selected.hit?.hit_summary?.entry_date ? (
                  <Typography.Text type="secondary">
                    入场 {selected.hit.hit_summary.entry_date} @{" "}
                    {selected.hit.hit_summary.entry_price}
                  </Typography.Text>
                ) : null}
              </Space>
            ) : null}
          </Card>
        </Col>
        ) : null}
      </Row>

      {strategyId ? (
      <Card title="事后胜率追踪（按持有窗）">
        <Table
          size="small"
          rowKey="horizon"
          dataSource={hitTracking?.summary ?? []}
          columns={trackingColumns}
          pagination={false}
          locale={{ emptyText: <Empty description="尚无回填记录" /> }}
        />
      </Card>
      ) : null}
    </div>
  );
}
