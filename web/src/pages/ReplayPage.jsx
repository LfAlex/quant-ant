import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Drawer,
  Empty,
  Row,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import EChart from "../components/EChart.jsx";
import StockLink from "../components/StockLink.jsx";
import StockKLineChart from "../components/StockKLineChart.jsx";
import { buildIntradayOption } from "../components/intraday.js";
import { api, errorText } from "../api.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";

function num(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toFixed(digits);
}

function pct(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(2)}%`;
}

function money(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  const abs = Math.abs(Number(value));
  if (abs >= 1e12) {
    return `${(Number(value) / 1e12).toFixed(2)} 万亿`;
  }
  return `${(Number(value) / 1e8).toFixed(2)} 亿`;
}

function signColor(value) {
  return Number(value) >= 0 ? "success" : "danger";
}

const STAGE_COLORS = { 冰点: "blue", 修复: "cyan", 发酵: "orange", 高潮: "red", 退潮: "purple" };
const SEAT_COLORS = { 机构: "blue", 北向: "geekblue", 游资: "orange" };

// 用模块级常量保持引用稳定，避免每次渲染都重建图表指标
const DAY_K_INDICATORS = {
  ma: true, boll: false, volume: true, macd: true, kdj: false, rsi: false,
};

const TEMPLATES = [
  { key: "limit-up", label: "涨停复盘" },
  { key: "top-traders", label: "龙虎榜复盘" },
  { key: "volume", label: "爆量复盘" },
  { key: "sentiment", label: "情绪复盘" },
];

const emptyPayload = () => Object.fromEntries(TEMPLATES.map((item) => [item.key, null]));

function pctChange(value) {
  if (value === null || value === undefined) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(1)}%`;
}

function CurveChart({ curve, loading }) {
  const missingDays = curve.filter((item) => item.missing);
  const option = useMemo(
    () => ({
      tooltip: { trigger: "axis" },
      legend: { bottom: 0 },
      grid: { left: 46, right: 16, top: 24, bottom: 46 },
      xAxis: { type: "category", data: curve.map((item) => item.trade_date.slice(5)) },
      yAxis: { type: "value" },
      series: [
        {
          name: "涨停",
          type: "bar",
          data: curve.map((item) => (item.missing ? null : item.limit_up ?? null)),
          itemStyle: { color: "#d9363e" },
        },
        {
          name: "炸板",
          type: "bar",
          data: curve.map((item) => (item.missing ? null : item.limit_break ?? null)),
          itemStyle: { color: "#fa8c16" },
        },
        {
          name: "最高板",
          type: "line",
          smooth: true,
          connectNulls: false,
          yAxisIndex: 0,
          data: curve.map((item) => (item.missing ? null : item.max_boards ?? null)),
          lineStyle: { color: "#2f6fed" },
        },
      ],
    }),
    [curve]
  );
  return curve.length ? (
    <div>
      <Typography.Paragraph type="secondary" className="curve-chart-note">
        空白为未采集，0 为数据源成功返回空池；缺失 {missingDays.length} 天
        {missingDays.length ? `：${missingDays.map((item) => item.trade_date).join("、")}` : ""}
      </Typography.Paragraph>
      <EChart option={option} height={300} />
    </div>
  ) : <Empty description={loading ? "加载中" : "窗口内无涨停数据"} />;
}

function SeatStockDetails({ seat, onSelect }) {
  const stockList = (items, field) => items.length ? (
    <Space direction="vertical" size={4}>
      {items.map((item) => (
        <Button key={item.symbol} type="link" size="small" onClick={() => onSelect(item.symbol)}>
          {item.name || item.symbol} · {field === "buy_amount" ? "买入" : "卖出"} {money(item[field])}
        </Button>
      ))}
    </Space>
  ) : <Typography.Text type="secondary">无</Typography.Text>;
  return (
    <Row gutter={24}>
      <Col span={12}>
        <Typography.Text strong>买入个股</Typography.Text>
        {stockList(seat.bought_stocks || [], "buy_amount")}
      </Col>
      <Col span={12}>
        <Typography.Text strong>卖出个股</Typography.Text>
        {stockList(seat.sold_stocks || [], "sell_amount")}
      </Col>
    </Row>
  );
}

function TraderStockDrawer({ stock, day, rows, columns, onClose }) {
  const [minutePayload, setMinutePayload] = useState(null);
  const [minuteLoading, setMinuteLoading] = useState(false);
  const [minuteError, setMinuteError] = useState(null);
  const symbol = stock?.symbol;
  const tradeDate = day?.format("YYYY-MM-DD");

  useEffect(() => {
    if (!symbol || !tradeDate) return undefined;
    let cancelled = false;
    setMinuteLoading(true);
    setMinuteError(null);
    setMinutePayload(null);
    api.get(`/api/stocks/${encodeURIComponent(symbol)}/kline`, {
      period: "1", adjust: "raw", start: tradeDate, end: tradeDate, limit: 500,
    })
      .then((data) => {
        if (!cancelled) setMinutePayload(data);
      })
      .catch((error) => {
        if (!cancelled) setMinuteError(errorText(error));
      })
      .finally(() => {
        if (!cancelled) setMinuteLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [symbol, tradeDate]);

  const minuteOption = useMemo(() => {
    const points = (minutePayload?.bars || []).map((bar) => ({
      ...bar,
      time: String(bar.datetime || "").slice(11, 16),
    }));
    return points.length ? buildIntradayOption(points, null) : null;
  }, [minutePayload]);

  return (
    <Drawer
      title={stock ? `${stock.name || stock.symbol} ${stock.symbol} · ${tradeDate} 龙虎榜` : "龙虎榜详情"}
      open={Boolean(stock)}
      onClose={onClose}
      width={1100}
      destroyOnHidden
    >
      <div className="page-stack">
        <Alert
          type="info"
          showIcon
          message={(stock?.reasons || []).join("；") || "未提供上榜原因"}
        />
        <Card title="当日行情">
          <Tabs
            items={[
              {
                key: "intraday",
                label: "当日分时",
                children: minuteError ? (
                  <Alert type="warning" showIcon message={`分时数据不可用：${minuteError}`} />
                ) : minuteOption ? (
                  <EChart option={minuteOption} height={340} />
                ) : (
                  <Empty description={minuteLoading ? "分时加载中" : "当日暂无分钟数据"} />
                ),
              },
              {
                key: "day",
                label: "日 K",
                children: symbol ? (
                  <StockKLineChart
                    symbol={symbol}
                    period="day"
                    end={tradeDate}
                    realtime={false}
                    indicators={DAY_K_INDICATORS}
                  />
                ) : null,
              },
            ]}
          />
        </Card>
        <Card title="买入与卖出席位">
          <Table
            size="small"
            rowKey={(row) => `${row.symbol}-${row.seat_name}-${row.reason}`}
            dataSource={rows}
            columns={columns}
            pagination={false}
            scroll={{ x: 900 }}
          />
        </Card>
      </div>
    </Drawer>
  );
}

function Thermometer({ sentiment }) {
  const value = sentiment?.thermometer?.value ?? sentiment?.summary?.thermometer ?? 0;
  const option = useMemo(
    () => ({
      series: [
        {
          type: "gauge",
          min: 0,
          max: 100,
          startAngle: 210,
          endAngle: -30,
          axisLine: {
            lineStyle: {
              width: 18,
              color: [
                [0.2, "#1677ff"],
                [0.45, "#13c2c2"],
                [0.7, "#fa8c16"],
                [0.85, "#f5222d"],
                [1, "#722ed1"],
              ],
            },
          },
          pointer: { width: 4 },
          axisTick: { show: false },
          splitLine: { length: 10 },
          axisLabel: { distance: 22, fontSize: 11 },
          detail: {
            valueAnimation: true,
            formatter: (value) => num(value, 1),
            fontSize: 26,
            offsetCenter: [0, "55%"],
          },
          data: [{ value }],
        },
      ],
    }),
    [value]
  );
  return <EChart option={option} height={260} />;
}

export default function ReplayPage() {
  const { tradeDate, setTradeDate, error: calendarError } = useLatestTradeDate();
  const [payloads, setPayloads] = useState(emptyPayload);
  const [loading, setLoading] = useState(false);
  const [selectedTraderSymbol, setSelectedTraderSymbol] = useState(null);

  const load = useCallback((date) => {
    if (!date) {
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    const day = date.format("YYYY-MM-DD");
    setSelectedTraderSymbol(null);
    Promise.all(
      TEMPLATES.map((item) =>
        api
          .get(`/api/replay/${day}/${item.key}`)
          .then((data) => [item.key, data])
          .catch((error) => [item.key, { error: errorText(error) }])
      )
    ).then((results) => {
      if (cancelled) {
        return;
      }
      const next = emptyPayload();
      const errors = [];
      for (const [key, data] of results) {
        if (data && data.error) {
          errors.push(`${key}: ${data.error}`);
          continue;
        }
        next[key] = data;
      }
      setPayloads(next);
      if (errors.length) {
        message.error(`部分模板加载失败：${errors.join("；")}`);
      }
      setLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => load(tradeDate), [load, tradeDate]);

  const limitUp = payloads["limit-up"];
  const traders = payloads["top-traders"];
  const volume = payloads.volume;
  const sentiment = payloads.sentiment;

  const limitUpOption = {
    summary: limitUp?.summary || {},
    curve: limitUp?.curve || [],
  };

  const poolColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value, record) => <StockLink symbol={value} name={record.name} />,
    },
    {
      title: "题材概念",
      dataIndex: "concepts",
      width: 200,
      render: (values) => (values || []).slice(0, 3).map((value) => <Tag key={value}>{value}</Tag>),
    },
    {
      title: "主力净流入",
      dataIndex: "main_net_amount",
      width: 120,
      render: (value) => money(value),
    },
    {
      title: "连板",
      dataIndex: "consec_boards",
      width: 70,
      render: (value) => (value === null || value === undefined ? "-" : `${value} 板`),
    },
    { title: "首封", dataIndex: "first_time", width: 100 },
    { title: "末封", dataIndex: "last_time", width: 100 },
    { title: "开板", dataIndex: "open_count", width: 70 },
    { title: "封单额", dataIndex: "seal_amount", width: 110, render: (value) => money(value) },
    { title: "封成比", dataIndex: "seal_rate", width: 90, render: (value) => pctChange(value) },
    { title: "换手率", dataIndex: "turnover_rate", width: 90, render: (value) => (value === null || value === undefined ? "-" : `${num(value)}%`) },
    { title: "成交额", dataIndex: "amount", width: 110, render: (value) => money(value) },
  ];

  const seatColumns = [
    { title: "席位", dataIndex: "seat_name", width: 260, ellipsis: true },
    {
      title: "类型",
      dataIndex: "category",
      width: 80,
      render: (value) => <Tag color={SEAT_COLORS[value] || "default"}>{value}</Tag>,
    },
    { title: "买入", dataIndex: "buy_amount", width: 110, render: (value) => money(value) },
    { title: "卖出", dataIndex: "sell_amount", width: 110, render: (value) => money(value) },
    {
      title: "净买额",
      dataIndex: "net_amount",
      width: 120,
      render: (value) => (
        <Typography.Text type={signColor(value)}>{money(value)}</Typography.Text>
      ),
    },
    { title: "涉及个股", dataIndex: "symbols", width: 90 },
  ];

  const symbolColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value, record) => (
        <Button type="link" onClick={() => setSelectedTraderSymbol(value)}>
          {record.name ? `${record.name} ${value}` : value}
        </Button>
      ),
    },
    {
      title: "上榜原因",
      dataIndex: "reasons",
      width: 220,
      ellipsis: true,
      render: (value) => (Array.isArray(value) ? value.join(" / ") : "-"),
    },
    { title: "买入", dataIndex: "buy_amount", width: 110, render: (value) => money(value) },
    { title: "卖出", dataIndex: "sell_amount", width: 110, render: (value) => money(value) },
    {
      title: "净买额",
      dataIndex: "net_amount",
      width: 120,
      render: (value) => (
        <Typography.Text type={signColor(value)}>{money(value)}</Typography.Text>
      ),
    },
  ];

  const rawColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value) => <StockLink symbol={value} />,
    },
    { title: "席位", dataIndex: "seat_name", ellipsis: true },
    {
      title: "类型",
      dataIndex: "category",
      width: 80,
      render: (value) => <Tag color={SEAT_COLORS[value] || "default"}>{value}</Tag>,
    },
    { title: "上榜原因", dataIndex: "reason", ellipsis: true },
    { title: "买入", dataIndex: "buy_amount", width: 110, render: (value) => money(value) },
    { title: "卖出", dataIndex: "sell_amount", width: 110, render: (value) => money(value) },
    {
      title: "净买额",
      dataIndex: "net_amount",
      width: 120,
      render: (value) => (
        <Typography.Text type={signColor(value)}>{money(value)}</Typography.Text>
      ),
    },
  ];

  const burstColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value) => <StockLink symbol={value} />,
    },
    { title: "涨幅", dataIndex: "pct_change", width: 90, render: (value) => pct(value) },
    { title: "量比(5日)", dataIndex: "vol_ratio_5", width: 100, render: (value) => num(value, 2) },
    { title: "额比(5日)", dataIndex: "amount_ratio_5", width: 100, render: (value) => num(value, 2) },
    { title: "换手比", dataIndex: "turnover_ratio_5", width: 100, render: (value) => num(value, 2) },
    { title: "换手率", dataIndex: "turnover_rate", width: 90, render: (value) => (value === null || value === undefined ? "-" : `${num(value)}%`) },
    { title: "成交额", dataIndex: "amount", width: 110, render: (value) => money(value) },
    { title: "爆量分", dataIndex: "score", width: 90 },
  ];

  const turnoverColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value) => <StockLink symbol={value} />,
    },
    { title: "换手率", dataIndex: "turnover_rate", width: 90, render: (value) => (value === null || value === undefined ? "-" : `${num(value)}%`) },
    { title: "换手比(5日)", dataIndex: "turnover_ratio_5", width: 110, render: (value) => num(value, 2) },
    { title: "涨幅", dataIndex: "pct_change", width: 90, render: (value) => pct(value) },
    { title: "成交额", dataIndex: "amount", width: 110, render: (value) => money(value) },
  ];

  const componentRows = Object.entries(sentiment?.five_stage?.components || {}).map(([key, item]) => ({
    key,
    name: {
      limit_up: "涨停家数",
      height: "连板高度",
      seal: "封板率",
      breadth: "涨跌家数",
      margin: "两融变化",
    }[key] || key,
    ...item,
  }));

  const ladder = limitUp?.ladder || [];
  const seal = limitUp?.seal_quality || {};
  const selectedTraderStock = (traders?.symbols || []).find(
    (item) => item.symbol === selectedTraderSymbol
  ) || null;
  const selectedTraderRows = (traders?.rows || []).filter(
    (item) => item.symbol === selectedTraderSymbol
  );

  const limitUpTab = (
    <div className="page-stack">
      {limitUp?.empty ? (
        <Alert type="info" showIcon message="当日无涨停池数据" description="请确认已运行 ingest_limit_pool 或完整日终链路。" />
      ) : null}
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="涨停" value={limitUpOption.summary.limit_up ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="炸板" value={limitUpOption.summary.limit_break ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="炸板率" value={num((limitUpOption.summary.break_rate ?? 0) * 100, 1)} suffix="%" />
        </Card>
        <Card loading={loading}>
          <Statistic title="最高连板" value={limitUpOption.summary.max_boards ?? 0} suffix="板" />
        </Card>
        <Card loading={loading}>
          <Statistic title="一字板" value={seal.one_word_count ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="平均封成比" value={pctChange(seal.avg_seal_rate)} />
        </Card>
      </div>
      <Card title={`近 ${limitUpOption.summary.window_days ?? 20} 日涨停/炸板曲线`} loading={loading}>
        <CurveChart curve={limitUpOption.curve} loading={loading} />
      </Card>
      <Card title="连板梯队" loading={loading}>
        {ladder.length ? (
          <div className="page-stack">
            {ladder.map((level) => (
              <div key={level.boards}>
                <Space size={8} wrap>
                  <Tag color="red">{level.boards} 板</Tag>
                  <Typography.Text strong>{level.count} 家</Typography.Text>
                  <Typography.Text type="secondary">按首封时间、主力净流入排序</Typography.Text>
                </Space>
                {(level.themes || [{ name: "全部", symbols: level.symbols || [] }]).map((theme) => (
                  <div key={theme.name} style={{ marginTop: 12 }}>
                    <Tag color="blue">{theme.name} · {theme.symbols.length} 家</Tag>
                    <div className="tag-list" style={{ marginTop: 8 }}>
                      {theme.symbols.map((item) => (
                        <span key={item.symbol}>
                          <StockLink symbol={item.symbol} name={item.name} />
                          <Typography.Text type="secondary" style={{ marginLeft: 4 }}>
                            {String(item.first_time || "-").includes(":")
                              ? String(item.first_time).slice(11, 19)
                              : item.first_time}
                            {item.main_net_amount !== null && item.main_net_amount !== undefined
                              ? ` · 主力 ${money(item.main_net_amount)}`
                              : ""}
                          </Typography.Text>
                        </span>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            ))}
          </div>
        ) : (
          <Empty description="暂无连板梯队" />
        )}
      </Card>
      <Row gutter={16}>
        <Col xs={24} xl={12}>
          <Card title="涨停龙头" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={limitUp?.leaders || []}
              columns={poolColumns}
              pagination={{ pageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 只` }}
              scroll={{ x: 900 }}
              locale={{ emptyText: <Empty description="暂无涨停个股" /> }}
            />
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="炸板榜" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={limitUp?.break_list || []}
              columns={poolColumns}
              pagination={{ pageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 只` }}
              scroll={{ x: 900 }}
              locale={{ emptyText: <Empty description="暂无炸板个股" /> }}
            />
          </Card>
        </Col>
      </Row>
    </div>
  );

  const traderTab = (
    <div className="page-stack">
      {traders?.empty ? (
        <Alert type="info" showIcon message="当日无龙虎榜数据" description="请确认已运行 ingest_top_traders 或完整日终链路。" />
      ) : null}
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="席位记录" value={traders?.summary?.rows ?? 0} suffix="条" />
        </Card>
        <Card loading={loading}>
          <Statistic title="独立席位" value={traders?.summary?.seats ?? 0} suffix="个" />
        </Card>
        <Card loading={loading}>
          <Statistic title="涉及个股" value={traders?.summary?.symbols ?? 0} suffix="只" />
        </Card>
        {(traders?.categories || []).map((item) => (
          <Card key={item.label} loading={loading}>
            <Statistic
              title={`${item.label}净买`}
              value={money(item.net)}
              valueStyle={{ color: Number(item.net) >= 0 ? "#d9363e" : "#2f9e44" }}
            />
            <Typography.Text type="secondary">{item.rows} 条</Typography.Text>
          </Card>
        ))}
      </div>
      <Row gutter={16}>
        <Col xs={24} xl={12}>
          <Card title="席位净买榜" loading={loading}>
            <Table
              size="small"
              rowKey="seat_name"
              dataSource={traders?.seats || []}
              columns={seatColumns}
              pagination={{ pageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 个席位` }}
              expandable={{
                expandedRowRender: (record) => (
                  <SeatStockDetails seat={record} onSelect={setSelectedTraderSymbol} />
                ),
              }}
              scroll={{ x: 780 }}
              locale={{ emptyText: <Empty description="暂无席位数据" /> }}
            />
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="上榜个股（点击下钻）" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={traders?.symbols || []}
              columns={symbolColumns}
              pagination={{ pageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 只` }}
              onRow={(record) => ({
                onClick: () => setSelectedTraderSymbol(record.symbol),
                style: { cursor: "pointer" },
              })}
              scroll={{ x: 780 }}
              locale={{ emptyText: <Empty description="暂无个股数据" /> }}
            />
          </Card>
        </Col>
      </Row>
      <TraderStockDrawer
        stock={selectedTraderStock}
        day={tradeDate}
        rows={selectedTraderRows}
        columns={rawColumns}
        onClose={() => setSelectedTraderSymbol(null)}
      />
    </div>
  );

  const volumeTab = (
    <div className="page-stack">
      {volume?.empty ? (
        <Alert type="info" showIcon message="当日无爆量数据" description="需要在 data/daily 中存在当月日线分区。" />
      ) : null}
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="样本个股" value={volume?.summary?.symbols ?? 0} suffix="只" />
        </Card>
        <Card loading={loading}>
          <Statistic
            title={`量比≥${num(volume?.summary?.ratio_threshold, 1)}`}
            value={volume?.summary?.above_threshold ?? 0}
            suffix="只"
          />
        </Card>
        <Card loading={loading}>
          <Statistic title="平均量比" value={num(volume?.stats?.avg_vol_ratio, 2)} />
        </Card>
        <Card loading={loading}>
          <Statistic title="最大量比" value={num(volume?.stats?.max_vol_ratio, 2)} />
        </Card>
        <Card loading={loading}>
          <Statistic title="上涨 / 下跌" value={`${volume?.stats?.up_count ?? 0} / ${volume?.stats?.down_count ?? 0}`} />
        </Card>
      </div>
      <Row gutter={16}>
        <Col xs={24} xl={14}>
          <Card title="爆量榜（量比 × 涨幅）" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={volume?.burst || []}
              columns={burstColumns}
              pagination={{ pageSize: 10, showSizeChanger: false }}
              scroll={{ x: 900 }}
              locale={{ emptyText: <Empty description="暂无爆量个股" /> }}
            />
          </Card>
        </Col>
        <Col xs={24} xl={10}>
          <Card title="换手异常榜" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={volume?.turnover || []}
              columns={turnoverColumns}
              pagination={{ pageSize: 10, showSizeChanger: false }}
              locale={{ emptyText: <Empty description="暂无换手异常" /> }}
            />
          </Card>
        </Col>
      </Row>
    </div>
  );

  const breadth = sentiment?.advance_decline || {};
  const margin = sentiment?.margin || {};
  const stageInfo = sentiment?.summary || {};

  const sentimentTab = (
    <div className="page-stack">
      {sentiment?.empty ? (
        <Alert type="info" showIcon message="当日无情绪数据" description="情绪模板依赖涨停池、日线与两融明细。" />
      ) : null}
      <Row gutter={16}>
        <Col xs={24} xl={10}>
          <Card title="情绪温度计" loading={loading}>
            <Thermometer sentiment={sentiment} />
            <div className="toolbar" style={{ justifyContent: "center" }}>
              <Tag color={STAGE_COLORS[stageInfo.stage] || "default"}>{stageInfo.stage || "-"}</Tag>
              <Tag>{stageInfo.trend || "-"}</Tag>
            </div>
          </Card>
        </Col>
        <Col xs={24} xl={14}>
          <Card title="五段位置因子" loading={loading}>
            <Table
              size="small"
              rowKey="key"
              dataSource={componentRows}
              pagination={false}
              columns={[
                { title: "因子", dataIndex: "name" },
                { title: "得分", dataIndex: "score", width: 90, render: (value) => num(value, 1) },
                { title: "当前值", dataIndex: "value", width: 120, render: (value) => (value === null || value === undefined ? "-" : num(value, 2)) },
                { title: "权重", dataIndex: "weight", width: 80, render: (value) => pctChange(value) },
              ]}
              locale={{ emptyText: <Empty description="暂无情绪因子" /> }}
            />
          </Card>
        </Col>
      </Row>
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="涨停" value={stageInfo.limit_up ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="炸板" value={stageInfo.limit_break ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="最高板" value={stageInfo.max_boards ?? 0} suffix="板" />
        </Card>
        <Card loading={loading}>
          <Statistic title="上涨 / 下跌" value={`${breadth.up ?? 0} / ${breadth.down ?? 0}`} />
        </Card>
        <Card loading={loading}>
          <Statistic title="两融余额" value={money(margin.balance)} />
        </Card>
        <Card loading={loading}>
          <Statistic
            title="两融 5 日变化"
            value={money(margin.delta_5d)}
            valueStyle={{ color: Number(margin.delta_5d) >= 0 ? "#d9363e" : "#2f9e44" }}
          />
        </Card>
      </div>
      <Card title="近 20 日市场情绪曲线" loading={loading}>
        <CurveChart curve={sentiment?.curve || []} loading={loading} />
      </Card>
    </div>
  );

  return (
    <div className="page-stack">
      {calendarError ? <Alert type="error" showIcon message="无法确定最近交易日" description={calendarError} /> : null}
      <Card>
        <div className="toolbar">
          <DatePicker
            value={tradeDate}
            onChange={(value) => value && setTradeDate(value)}
            allowClear={false}
            disabled={!tradeDate}
          />
          <Typography.Text type="secondary">
            {tradeDate?.format("YYYY-MM-DD") || "正在确定最新交易日"} 复盘模板
          </Typography.Text>
          <Typography.Text type="secondary">
            收盘后由日终链路写入涨停池、龙虎榜与两融；数据全部来自本地表与 Parquet。
          </Typography.Text>
        </div>
      </Card>
      <Card>
        <Tabs
          items={TEMPLATES.map((item) => ({
            key: item.key,
            label: item.label,
            children: {
              "limit-up": limitUpTab,
              "top-traders": traderTab,
              volume: volumeTab,
              sentiment: sentimentTab,
            }[item.key],
          }))}
        />
      </Card>
    </div>
  );
}
