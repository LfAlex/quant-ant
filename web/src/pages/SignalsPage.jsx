import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Card,
  Col,
  DatePicker,
  Empty,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import EChart from "../components/EChart.jsx";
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
        const preferred = rows.find((row) => row.status === "active") || rows[0];
        if (preferred) {
          setStrategyId(preferred.strategy_id);
        }
      })
      .catch((error) => message.error(`加载策略失败：${errorText(error)}`));
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!strategyId) {
      setPayload(null);
      setHitTracking(null);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    const dateParam = tradeDate ? tradeDate.format("YYYY-MM-DD") : undefined;
    Promise.all([
      api.get("/api/signals", compactParams({ strategy_id: strategyId, date: dateParam })),
      api.get("/api/signals/hit-tracking", { strategy_id: strategyId }),
    ])
      .then(([signalsPayload, tracking]) => {
        if (cancelled) {
          return;
        }
        setPayload(signalsPayload);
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

  const columns = [
    { title: "#", dataIndex: "rank", width: 56 },
    {
      title: "代码",
      dataIndex: "symbol",
      width: 120,
      render: (value) => <Typography.Text strong>{value}</Typography.Text>,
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
          <Select
            style={{ minWidth: 280 }}
            placeholder="选择策略"
            value={strategyId ?? undefined}
            onChange={setStrategyId}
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

      {strategies.length === 0 ? (
        <Alert
          type="info"
          showIcon
          message="还没有策略"
          description="先到「策略配置」创建并激活策略，日终链路出榜后这里会显示 TopN。"
        />
      ) : null}

      <div className="stat-grid">
        <Card>
          <Statistic title="入榜股票" value={signals.length} suffix="只" />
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
        <Col xs={24} xl={15}>
          <Card
            title="选股榜单"
            extra={
              <Typography.Text type="secondary">
                {selected ? `已选 ${selected.symbol}` : "点击行查看因子贡献"}
              </Typography.Text>
            }
          >
            <Table
              size="middle"
              rowKey="symbol"
              loading={loading}
              dataSource={signals}
              columns={columns}
              pagination={{ pageSize: 20, showSizeChanger: false }}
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
        <Col xs={24} xl={9}>
          <Card title="因子贡献雷达">
            {radarOption ? (
              <EChart option={radarOption} height={300} />
            ) : (
              <Empty description="选择一只股票查看雷达" />
            )}
            {selected ? (
              <Space direction="vertical" size={4} style={{ width: "100%" }}>
                <Typography.Text strong>{selected.symbol}</Typography.Text>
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
      </Row>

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
    </div>
  );
}
