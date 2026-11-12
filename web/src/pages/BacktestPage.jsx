import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Descriptions,
  Empty,
  Form,
  InputNumber,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { DownloadOutlined } from "@ant-design/icons";
import EChart from "../components/EChart.jsx";
import LineageModal from "../components/LineageModal.jsx";
import { api, compactParams, downloadPdf, errorText } from "../api.js";

const STATUS_COLORS = {
  running: "processing",
  done: "success",
  failed: "error",
};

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

const DEAL_OPTIONS = [
  { value: "T1_open", label: "T+1 开盘" },
  { value: "current_bar", label: "当根 K 线" },
];

function pct(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

function num(value, digits = 4) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toFixed(digits);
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
  const [searchParams] = useSearchParams();
  const [strategies, setStrategies] = useState([]);
  const [runs, setRuns] = useState([]);
  const [report, setReport] = useState(null);
  const [selectedRunId, setSelectedRunId] = useState(null);
  const [submitLoading, setSubmitLoading] = useState(false);
  const [loadingRuns, setLoadingRuns] = useState(false);
  const [reportDownloading, setReportDownloading] = useState(null);
  const [form] = Form.useForm();
  const pollTimer = useRef(null);
  const pendingRun = useRef(null);

  const strategyId = Form.useWatch("strategy_id", form);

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

  const loadReport = useCallback((runId) => {
    if (!runId) {
      setReport(null);
      return Promise.resolve(null);
    }
    return api
      .get(`/api/backtest/${runId}/report`)
      .then((payload) => {
        const trades = (payload.trades || []).map((row, index) => ({
          ...row,
          key: `${row.trade_date}-${row.symbol}-${row.side}-${index}`,
        }));
        setReport({ ...payload, trades });
        return payload;
      })
      .catch((error) => {
        message.error(`加载回测报告失败：${errorText(error)}`);
        return null;
      });
  }, []);

  const loadRuns = useCallback(
    (targetStrategy) => {
      if (!targetStrategy) {
        setRuns([]);
        return Promise.resolve([]);
      }
      setLoadingRuns(true);
      return api
        .get("/api/backtest/runs", compactParams({ strategy_id: targetStrategy, limit: 50 }))
        .then((payload) => {
          setRuns(payload.runs);
          return payload.runs;
        })
        .catch((error) => {
          message.error(`加载回测记录失败：${errorText(error)}`);
          return [];
        })
        .finally(() => setLoadingRuns(false));
    },
    []
  );

  useEffect(() => {
    api
      .get("/api/strategies")
      .then((rows) => {
        setStrategies(rows);
        const fromQuery = Number(searchParams.get("strategy"));
        const preferred =
          rows.find((row) => row.strategy_id === fromQuery) ||
          rows.find((row) => row.status === "active") ||
          rows[0];
        if (preferred) {
          form.setFieldValue("strategy_id", preferred.strategy_id);
        }
      })
      .catch((error) => message.error(`加载策略失败：${errorText(error)}`));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!strategyId) {
      return;
    }
    let cancelled = false;
    api
      .get(`/api/strategies/${strategyId}`)
      .then((detail) => {
        if (cancelled) {
          return;
        }
        const backtest = detail.config?.backtest || {};
        form.setFieldsValue({
          range:
            backtest.start && backtest.end
              ? [dayjs(backtest.start), dayjs(backtest.end)]
              : undefined,
          rebalance: "monthly",
          fee: backtest.fee,
          stamp: backtest.stamp,
          slippage: backtest.slippage,
          participation_cap: backtest.participation_cap,
          initial_cash: backtest.initial_cash,
          deal: backtest.deal,
        });
      })
      .catch((error) => message.error(`加载策略详情失败：${errorText(error)}`));
    loadRuns(strategyId).then((rows) => {
      const latest = rows[0];
      if (latest && latest.status === "done") {
        setSelectedRunId(latest.run_id);
        loadReport(latest.run_id);
      }
    });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [strategyId]);

  const running = runs.some((run) => run.status === "running");

  useEffect(() => {
    if (!running || !strategyId) {
      return undefined;
    }
    pollTimer.current = window.setInterval(() => {
      loadRuns(strategyId).then((rows) => {
        const pendingId = pendingRun.current;
        if (pendingId) {
          const finished = rows.find(
            (run) => run.run_id === pendingId && run.status !== "running"
          );
          if (finished) {
            pendingRun.current = null;
            setSelectedRunId(finished.run_id);
            loadReport(finished.run_id);
          }
        }
        if (selectedRunId) {
          const current = rows.find((run) => run.run_id === selectedRunId);
          if (current && current.status !== "running") {
            loadReport(selectedRunId);
          }
        }
      });
    }, 2500);
    return () => {
      window.clearInterval(pollTimer.current);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [running, strategyId, selectedRunId]);

  useEffect(() => {
    loadReport(selectedRunId);
  }, [loadReport, selectedRunId]);

  const handleSubmit = async (values) => {
    setSubmitLoading(true);
    const range = values.range || [];
    const payload = {
      strategy_id: values.strategy_id,
      rebalance: values.rebalance,
      fee: values.fee,
      stamp: values.stamp,
      slippage: values.slippage,
      participation_cap: values.participation_cap,
      initial_cash: values.initial_cash,
      deal: values.deal,
    };
    if (range[0]) {
      payload.start = range[0].format("YYYY-MM-DD");
    }
    if (range[1]) {
      payload.end = range[1].format("YYYY-MM-DD");
    }
    try {
      const submitted = await api.post("/api/backtest/run", payload);
      message.success(`回测 #${submitted.run_id} 已提交，正在后台执行`);
      pendingRun.current = submitted.run_id;
      setReport(null);
      await loadRuns(values.strategy_id);
    } catch (error) {
      message.error(`提交回测失败：${errorText(error)}`);
    } finally {
      setSubmitLoading(false);
    }
  };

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

  const runColumns = [
    { title: "Run", dataIndex: "run_id", width: 70 },
    {
      title: "状态",
      dataIndex: "status",
      width: 96,
      render: (value) => <Tag color={STATUS_COLORS[value] || "default"}>{value}</Tag>,
    },
    {
      title: "区间",
      dataIndex: "params",
      width: 200,
      render: (params) =>
        params?.start && params?.end ? `${params.start} ~ ${params.end}` : "-",
    },
    {
      title: "总收益",
      dataIndex: ["metrics", "total_return"],
      width: 100,
      render: (value) => pct(value),
    },
    {
      title: "夏普",
      dataIndex: ["metrics", "sharpe_ratio"],
      width: 90,
      render: (value) => num(value, 2),
    },
    {
      title: "回撤",
      dataIndex: ["metrics", "max_drawdown"],
      width: 100,
      render: (value) => pct(value),
    },
    {
      title: "创建时间",
      dataIndex: "created_at",
      render: (value) => (value ? dayjs(value).format("YYYY-MM-DD HH:mm") : "-"),
    },
  ];

  const tradeColumns = [
    { title: "日期", dataIndex: "trade_date", width: 110 },
    { title: "代码", dataIndex: "symbol", width: 110 },
    { title: "方向", dataIndex: "side", width: 70 },
    { title: "数量", dataIndex: "quantity", width: 90 },
    { title: "价格", dataIndex: "price", width: 100 },
    { title: "费用", dataIndex: "fee", width: 100 },
  ];

  const metrics = report?.metrics || {};
  const run = report?.run;

  return (
    <div className="page-stack">
      <Card title="提交回测">
        <Form
          form={form}
          layout="vertical"
          onFinish={handleSubmit}
          initialValues={{ rebalance: "monthly" }}
        >
          <Row gutter={16}>
            <Col xs={24} md={8} xl={6}>
              <Form.Item
                name="strategy_id"
                label="策略"
                rules={[{ required: true, message: "请选择策略" }]}
              >
                <Select
                  placeholder="选择策略"
                  options={strategies.map((row) => ({
                    value: row.strategy_id,
                    label: `${row.name} v${row.version} · ${row.status}`,
                  }))}
                  notFoundContent={<Empty description="尚无策略，请到配置台创建" />}
                />
              </Form.Item>
            </Col>
            <Col xs={24} md={10} xl={6}>
              <Form.Item name="range" label="回测区间">
                <DatePicker.RangePicker allowEmpty={[true, true]} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="rebalance" label="调仓频率">
                <Select options={REBALANCE_OPTIONS} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="deal" label="成交价">
                <Select allowClear options={DEAL_OPTIONS} placeholder="策略默认" />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="fee" label="佣金">
                <InputNumber min={0} max={0.01} step={0.0001} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="stamp" label="印花税">
                <InputNumber min={0} max={0.01} step={0.0001} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="slippage" label="滑点">
                <InputNumber min={0} max={0.1} step={0.0005} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="participation_cap" label="成交占比上限">
                <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={12} md={6} xl={3}>
              <Form.Item name="initial_cash" label="初始资金">
                <InputNumber min={1} step={10000} style={{ width: "100%" }} />
              </Form.Item>
            </Col>
            <Col xs={24} xl={6}>
              <Form.Item label=" ">
                <Space>
                  <Button type="primary" htmlType="submit" loading={submitLoading}>
                    提交回测
                  </Button>
                  <Typography.Text type="secondary">留空则使用策略配置默认值</Typography.Text>
                </Space>
              </Form.Item>
            </Col>
          </Row>
        </Form>
      </Card>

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
            <Button
              size="small"
              onClick={() => loadRuns(strategyId)}
              loading={loadingRuns}
              disabled={!strategyId}
            >
              刷新
            </Button>
          </Space>
        }
      >
        <Table
          size="small"
          rowKey="run_id"
          loading={loadingRuns}
          dataSource={runs}
          columns={runColumns}
          pagination={{ pageSize: 8, showSizeChanger: false }}
          onRow={(record) => ({
            onClick: () => {
              if (record.status === "running") {
                message.info(`回测 #${record.run_id} 仍在执行`);
                return;
              }
              setSelectedRunId(record.run_id);
            },
            style: {
              cursor: "pointer",
              background:
                record.run_id === selectedRunId ? "rgba(47, 111, 237, 0.06)" : undefined,
            },
          })}
          locale={{ emptyText: <Empty description="尚无回测记录" /> }}
        />
      </Card>

      {run?.status === "failed" ? (
        <Alert
          type="error"
          showIcon
          message={`回测 #${run.run_id} 失败`}
          description={run.error || "后台执行异常，请查看服务日志"}
        />
      ) : null}

      {report ? (
        <>
          <Card
            title={`回测报告 #${run?.run_id ?? ""}`}
            extra={
              <Space wrap>
                <Tag color={STATUS_COLORS[run?.status] || "default"}>{run?.status}</Tag>
                <Typography.Text type="secondary">
                  {run?.params?.start} ~ {run?.params?.end} ·{" "}
                  {run?.params?.rebalance || "-"} 调仓
                </Typography.Text>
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
