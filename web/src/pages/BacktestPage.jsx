import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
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
import StockLink from "../components/StockLink.jsx";
import { api, downloadPdf, errorText } from "../api.js";

const STATUS_COLORS = {
  running: "processing",
  done: "success",
  failed: "error",
};

const STATUS_LABELS = {
  running: "执行中",
  done: "已完成",
  failed: "失败",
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
    { title: "年化收益", value: metrics.annualized_return, percent: true },
    { title: "夏普", value: metrics.sharpe_ratio, digits: 3 },
    { title: "最大回撤", value: metrics.max_drawdown, percent: true },
    { title: "期末净值", value: metrics.final_nav, digits: 4 },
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
    return (
      <Card title="验证九条结论">
        <Empty description="本次回测未附带验证九条报告">
          <Typography.Text type="secondary">
            验证九条（样本内外 / Walk-forward / 参数高原 / 成本敏感性 / 多重检验 /
            牛熊分段 / 容量 / 压力）由 M2 验证流程产出并挂接配置版本，可在验证报告生成后查看。
          </Typography.Text>
        </Empty>
      </Card>
    );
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
  const reportRequest = useRef(0);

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

  const navOption = useMemo(() => {
    const nav = report?.nav ?? [];
    if (nav.length === 0) {
      return null;
    }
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
          data: nav.map((point) => Number(point.value)),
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
  ];

  const metrics = report?.metrics || {};
  const run = report?.run;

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
              pageSize: 10,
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
              <Descriptions.Item label="成交价">
                {run?.params?.deal || "-"}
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

          <Card title={`成交明细（${(report.trades || []).length}）`}>
            <Table
              size="small"
              rowKey="key"
              dataSource={report.trades || []}
              columns={tradeColumns}
              pagination={{ pageSize: 12, showSizeChanger: false }}
              locale={{ emptyText: <Empty description="报告中没有成交记录" /> }}
            />
          </Card>
        </>
      ) : null}
    </div>
  );
}
