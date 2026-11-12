import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Empty,
  Row,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { DownloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import EChart from "../components/EChart.jsx";
import { api, downloadPdf, errorText } from "../api.js";

function num(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toFixed(digits);
}

function signed(value, digits = 2) {
  const text = num(value, digits);
  if (text === "-") {
    return text;
  }
  return `${Number(value) > 0 ? "+" : ""}${text}%`;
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

const STAGE_COLORS = { 冰点: "blue", 修复: "cyan", 发酵: "orange", 高潮: "red", 退潮: "purple" };

export default function MarketPage() {
  const [tradeDate, setTradeDate] = useState(() => dayjs());
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);
  const [downloading, setDownloading] = useState(null);

  const handleReport = async (kind) => {
    setDownloading(kind);
    try {
      await downloadPdf(`/api/reports/${kind}`, {
        params: { date: tradeDate.format("YYYY-MM-DD") },
      });
      message.success(`${kind === "weekly" ? "周报" : "月报"}已开始下载`);
    } catch (error) {
      message.error(`报表生成失败：${errorText(error)}`);
    } finally {
      setDownloading(null);
    }
  };

  const load = useCallback((date) => {
    if (!date) {
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    api
      .get(`/api/market/${date.format("YYYY-MM-DD")}`)
      .then((data) => {
        if (!cancelled) {
          setPayload(data);
        }
      })
      .catch((error) => {
        if (!cancelled) {
          message.error(`加载市场分析失败：${errorText(error)}`);
          setPayload(null);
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
  }, []);

  useEffect(() => load(tradeDate), [load, tradeDate]);

  const breadth = payload?.breadth || {};
  const industries = payload?.industries || [];
  const index = payload?.indexes?.[0] || null;
  const sentiment = payload?.sentiment || {};
  const limitStats = payload?.limit_stats || {};

  const indexOption = useMemo(() => {
    const history = index?.history || [];
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 56, right: 16, top: 30, bottom: 28 },
      xAxis: { type: "category", data: history.map((point) => point.trade_date) },
      yAxis: { type: "value", scale: true },
      series: [
        {
          name: index?.name || "指数",
          type: "line",
          smooth: true,
          showSymbol: false,
          data: history.map((point) => point.close),
          areaStyle: { opacity: 0.08 },
          lineStyle: { width: 2 },
        },
      ],
    };
  }, [index]);

  const industryOption = useMemo(() => {
    const rows = industries.slice(0, 20);
    return {
      tooltip: {
        trigger: "axis",
        formatter: (params) => {
          const row = rows[params[0].dataIndex];
          return `${row.industry}<br/>均涨幅 ${signed(row.avg_pct)}<br/>上涨 ${row.up} / 下跌 ${row.down}`;
        },
      },
      grid: { left: 110, right: 32, top: 16, bottom: 24 },
      xAxis: { type: "value", axisLabel: { formatter: "{value}%" } },
      yAxis: { type: "category", inverse: true, data: rows.map((row) => row.industry) },
      series: [
        {
          type: "bar",
          data: rows.map((row) => ({
            value: row.avg_pct,
            itemStyle: { color: (row.avg_pct ?? 0) >= 0 ? "#d9363e" : "#2f9e44" },
          })),
          label: { show: true, position: "right", formatter: ({ value }) => `${num(value)}%` },
        },
      ],
    };
  }, [industries]);

  const breadthOption = useMemo(
    () => ({
      tooltip: { trigger: "item" },
      legend: { bottom: 0 },
      series: [
        {
          type: "pie",
          radius: ["48%", "72%"],
          center: ["50%", "44%"],
          label: { formatter: "{b}\n{c}" },
          data: [
            { name: "上涨", value: breadth.up ?? 0, itemStyle: { color: "#d9363e" } },
            { name: "下跌", value: breadth.down ?? 0, itemStyle: { color: "#2f9e44" } },
            { name: "平盘", value: breadth.flat ?? 0, itemStyle: { color: "#8c8c8c" } },
          ],
        },
      ],
    }),
    [breadth]
  );

  const gaugeOption = useMemo(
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
          data: [{ value: sentiment.thermometer ?? 0 }],
        },
      ],
    }),
    [sentiment]
  );

  const industryColumns = [
    { title: "行业", dataIndex: "industry" },
    { title: "均涨幅", dataIndex: "avg_pct", width: 100, render: (value) => signed(value) },
    { title: "上涨", dataIndex: "up", width: 80 },
    { title: "下跌", dataIndex: "down", width: 80 },
    { title: "成分数", dataIndex: "count", width: 90 },
    { title: "成交额", dataIndex: "amount", width: 120, render: (value) => money(value) },
  ];

  const empty = !loading && (!payload || payload.empty);

  return (
    <div className="page-stack">
      <Card>
        <div className="toolbar">
          <DatePicker
            value={tradeDate}
            onChange={(value) => value && setTradeDate(value)}
            allowClear={false}
          />
          <Typography.Text type="secondary">
            {payload?.trade_date ? `分析日 ${payload.trade_date}` : "选择交易日"}
          </Typography.Text>
          <Typography.Text type="secondary">
            指数来自本地快照，行业热力基于申万映射与当日日线，非交易日无数据。
          </Typography.Text>
          <Space>
            <Button
              icon={<DownloadOutlined />}
              loading={downloading === "weekly"}
              disabled={!tradeDate}
              onClick={() => handleReport("weekly")}
            >
              周报 PDF
            </Button>
            <Button
              icon={<DownloadOutlined />}
              loading={downloading === "monthly"}
              disabled={!tradeDate}
              onClick={() => handleReport("monthly")}
            >
              月报 PDF
            </Button>
          </Space>
        </div>
      </Card>

      {empty ? (
        <Alert
          type="info"
          showIcon
          message="当日暂无市场数据"
          description="请确认已运行日线更新、行业映射与指数快照入库。"
        />
      ) : null}

      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic
            title={index?.name || "沪深300"}
            value={index ? num(index.pct_change) : "-"}
            suffix="%"
            valueStyle={{ color: (index?.pct_change ?? 0) >= 0 ? "#d9363e" : "#2f9e44" }}
          />
          <Typography.Text type="secondary">收 {num(index?.close)}</Typography.Text>
        </Card>
        <Card loading={loading}>
          <Statistic title="上涨 / 下跌" value={`${breadth.up ?? 0} / ${breadth.down ?? 0}`} suffix="家" />
          <Typography.Text type="secondary">上涨占比 {num((breadth.up_ratio ?? 0) * 100, 1)}%</Typography.Text>
        </Card>
        <Card loading={loading}>
          <Statistic title="涨停 / 炸板" value={`${limitStats.limit_up ?? 0} / ${limitStats.limit_break ?? 0}`} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="最高连板" value={limitStats.max_boards ?? 0} suffix="板" />
        </Card>
        <Card loading={loading}>
          <Statistic title="情绪温度" value={num(sentiment.thermometer, 1)} />
          <Tag color={STAGE_COLORS[sentiment.stage] || "default"}>
            {sentiment.stage || "-"} · {sentiment.trend || "-"}
          </Tag>
        </Card>
      </div>

      <Row gutter={16}>
        <Col xs={24} xl={14}>
          <Card title="沪深300 近 20 日" loading={loading}>
            {index?.history?.length ? (
              <EChart option={indexOption} height={300} />
            ) : (
              <Empty description="暂无指数快照" />
            )}
          </Card>
        </Col>
        <Col xs={24} xl={10}>
          <Card title="涨跌家数" loading={loading}>
            {breadth.up || breadth.down ? (
              <EChart option={breadthOption} height={300} />
            ) : (
              <Empty description="暂无涨跌家数" />
            )}
          </Card>
        </Col>
      </Row>

      <Row gutter={16}>
        <Col xs={24} xl={16}>
          <Card title="行业热力（Top 20）" loading={loading}>
            {industries.length ? (
              <EChart option={industryOption} height={480} />
            ) : (
              <Empty description="暂无行业数据" />
            )}
          </Card>
        </Col>
        <Col xs={24} xl={8}>
          <Card title="情绪温度计" loading={loading}>
            <EChart option={gaugeOption} height={280} />
            <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
              温度计由涨停家数、连板高度、封板率、涨跌家数、两融变化加权得到；
              五段位置：冰点 / 修复 / 发酵 / 高潮 / 退潮。
            </Typography.Paragraph>
          </Card>
        </Col>
      </Row>

      <Card title="行业明细" loading={loading}>
        <Table
          size="small"
          rowKey="industry"
          dataSource={industries}
          columns={industryColumns}
          pagination={{ pageSize: 10, showSizeChanger: false }}
          locale={{ emptyText: <Empty description="暂无行业明细" /> }}
        />
      </Card>
    </div>
  );
}
