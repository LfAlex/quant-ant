import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Empty,
  Row,
  Segmented,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { DownloadOutlined } from "@ant-design/icons";
import EChart from "../components/EChart.jsx";
import StockLink from "../components/StockLink.jsx";
import { api, downloadPdf, errorText } from "../api.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";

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

export function flowStatusText(item) {
  if (item?.streak_direction === "inflow") return "连续3日流入";
  if (item?.streak_direction === "outflow") return "连续3日流出";
  if (item?.streak_direction === "mixed") return "方向不一致";
  return "数据不足";
}

export function buildIndustryFlowOption(flow) {
  const rows = flow?.items || [];
  const dates = flow?.trade_dates || [];
  const amounts = rows.flatMap((row) => row.daily.map((day) => Math.abs(day.amount ?? 0)));
  const limit = Math.max(...amounts, 1);
  return {
    tooltip: {
      formatter: ({ value }) => {
        const day = rows[value[1]]?.daily[value[0]];
        return `${rows[value[1]]?.industry || "-"}<br/>${dates[value[0]] || "-"}<br/>${money(day?.amount)}<br/>覆盖率 ${num((day?.coverage_ratio ?? 0) * 100, 1)}%`;
      },
    },
    grid: { left: 100, right: 80, top: 24, bottom: 48 },
    xAxis: { type: "category", data: dates },
    yAxis: { type: "category", inverse: true, data: rows.map((row) => row.industry) },
    visualMap: {
      min: -limit,
      max: limit,
      dimension: 2,
      calculable: true,
      orient: "vertical",
      right: 8,
      top: "center",
      text: ["流入", "流出"],
      inRange: { color: ["#2f9e44", "#f5f5f5", "#d9363e"] },
      formatter: (value) => `${(value / 1e8).toFixed(0)}亿`,
    },
    series: [{
      type: "heatmap",
      data: rows.flatMap((row, rowIndex) => row.daily.map((day, dayIndex) => ({
        value: [dayIndex, rowIndex, day.amount],
        itemStyle: day.amount === null || day.amount === undefined
          ? { color: "#d9d9d9" }
          : undefined,
      }))),
      label: {
        show: true,
        formatter: ({ value }) => value[2] === null || value[2] === undefined
          ? "-"
          : `${(value[2] / 1e8).toFixed(1)}亿`,
      },
      emphasis: { itemStyle: { borderColor: "#1677ff", borderWidth: 1 } },
    }],
  };
}

export function buildIndustryDailyFlowOption(flow, tradeDate) {
  const rows = (flow?.items || []).map((row) => {
    const day = row.daily?.find((item) => item.trade_date === tradeDate);
    return {
      industry: row.industry,
      amount: day?.amount ?? null,
      coverageRatio: day?.coverage_ratio ?? null,
    };
  }).sort((left, right) => {
    if (left.amount === null && right.amount === null) {
      return left.industry.localeCompare(right.industry, "zh-CN");
    }
    if (left.amount === null) return 1;
    if (right.amount === null) return -1;
    return Number(right.amount) - Number(left.amount);
  });
  return {
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "shadow" },
      formatter: (params) => {
        const row = rows[params[0].dataIndex];
        const coverage = row.coverageRatio === null ? "-" : `${num(row.coverageRatio * 100, 1)}%`;
        return `${tradeDate || "-"}<br/>${row.industry}<br/>${money(row.amount)}<br/>覆盖率 ${coverage}`;
      },
    },
    grid: { left: 100, right: 96, top: 24, bottom: 48 },
    xAxis: { type: "value", axisLabel: { formatter: (value) => `${(value / 1e8).toFixed(0)}亿` } },
    yAxis: { type: "category", inverse: true, data: rows.map((row) => row.industry) },
    series: [{
      name: "主力净流入",
      type: "bar",
      data: rows.map((row) => ({
        value: row.amount,
        itemStyle: {
          color: row.amount === null ? "#d9d9d9" : row.amount >= 0 ? "#d9363e" : "#2f9e44",
        },
      })),
      label: { show: true, position: "right", formatter: ({ value }) => money(value) },
    }],
  };
}

export function buildEtfProxyOption(proxy) {
  const rows = proxy?.days || [];
  return {
    tooltip: {
      trigger: "axis",
      formatter: (params) => {
        const row = rows[params[0].dataIndex];
        return `${row.trade_date}<br/>${money(row.estimated_amount)}<br/>覆盖 ${row.covered_etfs}/${row.expected_etfs} 只`;
      },
    },
    grid: { left: 72, right: 20, top: 24, bottom: 32 },
    xAxis: { type: "category", data: rows.map((row) => row.trade_date) },
    yAxis: { type: "value", axisLabel: { formatter: (value) => `${(value / 1e8).toFixed(0)}亿` } },
    series: [{
      type: "bar",
      data: rows.map((row) => ({
        value: row.estimated_amount,
        itemStyle: { color: (row.estimated_amount ?? 0) >= 0 ? "#d9363e" : "#2f9e44" },
      })),
      label: { show: true, position: "top", formatter: ({ value }) => money(value) },
    }],
  };
}

export function compareNullableNumbers(left, right) {
  const leftMissing = left === null || left === undefined || Number.isNaN(Number(left));
  const rightMissing = right === null || right === undefined || Number.isNaN(Number(right));
  if (leftMissing && rightMissing) return 0;
  if (leftMissing) return 1;
  if (rightMissing) return -1;
  return Number(left) - Number(right);
}

export function buildEtfColumns(proxy) {
  return [
    { title: "ETF", dataIndex: "name", width: 180, render: (value, row) => <StockLink symbol={row.symbol} name={value} showCode={false} /> },
    { title: "代码", dataIndex: "symbol", width: 110 },
    ...(proxy?.trade_dates || []).map((day, index) => ({
      title: day.slice(5),
      key: `daily-${day}`,
      width: 120,
      render: (_, row) => money(row.daily[index]?.estimated_amount),
      sorter: (left, right) => compareNullableNumbers(
        left.daily[index]?.estimated_amount,
        right.daily[index]?.estimated_amount,
      ),
      sortDirections: ["descend", "ascend"],
    })),
    {
      title: "近3日累计",
      dataIndex: "cumulative_estimated_amount",
      key: "cumulative",
      width: 130,
      render: (value) => money(value),
      sorter: (left, right) => compareNullableNumbers(
        left.cumulative_estimated_amount,
        right.cumulative_estimated_amount,
      ),
      sortDirections: ["descend", "ascend"],
      defaultSortOrder: "descend",
    },
  ];
}

export default function MarketPage() {
  const { tradeDate, setTradeDate, error: calendarError } = useLatestTradeDate(undefined, { dataOnly: true });
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);
  const [downloading, setDownloading] = useState(null);
  const [selectedFlowDate, setSelectedFlowDate] = useState(null);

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
  const industryFlow = payload?.industry_fund_flow || {};
  const flowItems = industryFlow.items || [];
  const flowTradeDates = industryFlow.trade_dates || [];
  const activeFlowDate = flowTradeDates.includes(selectedFlowDate)
    ? selectedFlowDate
    : flowTradeDates.at(-1);
  const nationalTeamProxy = payload?.national_team_proxy || {};
  const flowByIndustry = new Map(flowItems.map((item) => [item.industry, item]));
  const industryRows = industries.map((item) => ({
    ...item,
    flow: flowByIndustry.get(item.industry),
  }));
  const continuousFlows = flowItems.filter((item) => ["inflow", "outflow"].includes(item.streak_direction));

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

  const industryFlowOption = useMemo(() => buildIndustryFlowOption(industryFlow), [industryFlow]);
  const industryDailyFlowOption = useMemo(
    () => buildIndustryDailyFlowOption(industryFlow, activeFlowDate),
    [industryFlow, activeFlowDate],
  );
  const etfProxyOption = useMemo(() => buildEtfProxyOption(nationalTeamProxy), [nationalTeamProxy]);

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
    {
      title: "当日净额",
      width: 120,
      render: (_, row) => money(row.flow?.daily?.at(-1)?.amount),
    },
    {
      title: "近3日累计",
      width: 120,
      render: (_, row) => money(row.flow?.cumulative_amount),
    },
    {
      title: "连续状态",
      width: 130,
      render: (_, row) => (
        <Tag color={row.flow?.streak_direction === "inflow" ? "red" : row.flow?.streak_direction === "outflow" ? "green" : "default"}>
          {flowStatusText(row.flow)}
        </Tag>
      ),
    },
  ];

  const etfColumns = buildEtfColumns(nationalTeamProxy);

  const empty = !loading && (!payload || payload.empty);

  return (
    <div className="page-stack">
      {calendarError ? <Alert type="error" showIcon message="无法确定最近交易日" description={calendarError} /> : null}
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

      <Card title="行业资金流（近3日）" loading={loading}>
        {!loading && industryFlow.status && industryFlow.status !== "ready" ? (
          <Alert
            type="warning"
            showIcon
            message={industryFlow.status === "incomparable" ? "资金来源口径不一致" : "资金流数据不足"}
            description="缺少交易日、覆盖不足或来源混杂时，不计算三日累计和连续方向；缺失金额不会按 0 处理。"
            style={{ marginBottom: 16 }}
          />
        ) : null}
        {continuousFlows.length ? (
          <Space wrap style={{ marginBottom: 16 }}>
            {continuousFlows.slice(0, 8).map((item) => (
              <Tag key={item.industry} color={item.streak_direction === "inflow" ? "red" : "green"}>
                {item.industry} · {flowStatusText(item)} · {money(item.cumulative_amount)}
              </Tag>
            ))}
          </Space>
        ) : null}
        {flowItems.length ? (
          <>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: 12 }}>
              <Typography.Title level={5} style={{ margin: 0 }}>单日行业净流入排名</Typography.Title>
              <Segmented
                size="small"
                value={activeFlowDate}
                onChange={setSelectedFlowDate}
                options={flowTradeDates.map((day) => ({ label: day.slice(5), value: day }))}
              />
            </div>
            <EChart option={industryDailyFlowOption} height={Math.max(420, flowItems.length * 30)} />
            <Typography.Title level={5}>近3日行业资金流热力图</Typography.Title>
            <EChart option={industryFlowOption} height={Math.max(420, flowItems.length * 30)} />
          </>
        ) : (
          <Empty description="暂无行业资金流，请先回补最近三个开市日数据" />
        )}
      </Card>

      <Card title="核心宽基 ETF 净申购估算（国家队观察代理）" loading={loading}>
        <Alert
          type="info"
          showIcon
          message="观察代理，不是国家队真实交易流水"
          description={nationalTeamProxy.disclaimer || "该指标反映所选宽基ETF整体份额变化，不能识别申购主体。"}
          style={{ marginBottom: 16 }}
        />
        {nationalTeamProxy.status && nationalTeamProxy.status !== "ready" ? (
          <Alert
            type="warning"
            showIcon
            message="ETF 份额或参考价格不完整，暂不生成正式三日累计"
            style={{ marginBottom: 16 }}
          />
        ) : null}
        {nationalTeamProxy.items?.length ? (
          <>
            <div className="stat-grid">
              <Card>
                <Statistic
                  title="近3日净申购估算"
                  value={money(nationalTeamProxy.cumulative_estimated_amount)}
                />
              </Card>
              <Card>
                <Statistic
                  title="跟踪核心宽基 ETF"
                  value={nationalTeamProxy.days?.[0]?.expected_etfs ?? nationalTeamProxy.items.length}
                  suffix="只"
                />
              </Card>
            </div>
            <EChart option={etfProxyOption} height={260} />
            <Table
              size="small"
              rowKey="symbol"
              dataSource={nationalTeamProxy.items}
              columns={etfColumns}
              scroll={{ x: 760 }}
              pagination={{ defaultPageSize: 8, showSizeChanger: false }}
            />
          </>
        ) : (
          <Empty description="暂无 ETF 份额数据，请先回补至少四个开市日" />
        )}
      </Card>

      <Card title="行业明细" loading={loading}>
        <Table
          size="small"
          rowKey="industry"
          dataSource={industryRows}
          columns={industryColumns}
          scroll={{ x: 1000 }}
          pagination={{ defaultPageSize: 10, showSizeChanger: false }}
          locale={{ emptyText: <Empty description="暂无行业明细" /> }}
        />
      </Card>
    </div>
  );
}
