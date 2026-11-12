import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Col,
  DatePicker,
  Empty,
  Input,
  List,
  Popconfirm,
  Progress,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api, downloadPdf, errorText } from "../api.js";

const TERMINAL = new Set(["done", "degraded", "failed"]);
const STATUS_META = {
  running: { color: "processing", label: "运行中" },
  done: { color: "success", label: "成功" },
  degraded: { color: "warning", label: "降级" },
  failed: { color: "error", label: "失败" },
};
const STEP_COLORS = {
  done: "success",
  ok: "success",
  skipped: "default",
  degraded: "warning",
  warn: "warning",
  failed: "error",
  fail: "error",
  running: "processing",
};

function statusTag(status) {
  const meta = STATUS_META[status] || { color: "default", label: status || "未知" };
  return <Tag color={meta.color}>{meta.label}</Tag>;
}

function durationText(run, now) {
  if (!run?.started_at) {
    return "-";
  }
  const start = dayjs(run.started_at);
  const end = run.finished_at ? dayjs(run.finished_at) : dayjs(now);
  const seconds = Math.max(0, end.diff(start, "second"));
  if (seconds < 60) {
    return `${seconds}s`;
  }
  return `${Math.floor(seconds / 60)}m${seconds % 60}s`;
}

function formatTime(value) {
  return value ? dayjs(value).format("MM-DD HH:mm:ss") : "-";
}

function StepProgress({ steps }) {
  if (!steps || steps.length === 0) {
    return <Typography.Text type="secondary">等待第一步执行…</Typography.Text>;
  }
  const finished = steps.filter((step) => step.status !== "running").length;
  const failed = steps.some((step) => ["failed", "fail"].includes(step.status));
  const percent = Math.round((finished / steps.length) * 100);
  return (
    <Space direction="vertical" size={6} style={{ width: "100%" }}>
      <Progress
        percent={percent}
        size="small"
        status={failed ? "exception" : percent === 100 ? "success" : "active"}
        format={() => `${finished}/${steps.length}`}
      />
      <Space wrap size={4}>
        {steps.map((step) => (
          <Tag
            key={step.name}
            color={STEP_COLORS[step.status] || "default"}
            title={step.error || undefined}
          >
            {step.name}:{step.status}
          </Tag>
        ))}
      </Space>
    </Space>
  );
}

export default function WorkbenchPage() {
  const navigate = useNavigate();
  const [tradeDate, setTradeDate] = useState(() => dayjs());
  const [dateTouched, setDateTouched] = useState(false);
  const [mode, setMode] = useState("manual");
  const [force, setForce] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [runs, setRuns] = useState([]);
  const [detail, setDetail] = useState(null);
  const [activeRunId, setActiveRunId] = useState(null);
  const [loadingRuns, setLoadingRuns] = useState(false);
  const [reportIndex, setReportIndex] = useState([]);
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState([]);

  const loadRuns = useCallback(async () => {
    setLoadingRuns(true);
    try {
      const rows = await api.get("/api/pipeline/runs", { limit: 20 });
      const list = rows || [];
      setRuns(list);
      const active = list.find((item) => item.status === "running");
      setActiveRunId((previous) => previous ?? active?.run_id ?? null);
    } catch (error) {
      message.error(`加载运行列表失败：${errorText(error)}`);
    } finally {
      setLoadingRuns(false);
    }
  }, []);

  const loadReports = useCallback(async () => {
    try {
      const rows = await api.get("/api/reports/index", { limit: 12 });
      setReportIndex(rows || []);
    } catch {
      setReportIndex([]);
    }
  }, []);

  useEffect(() => {
    loadRuns();
    loadReports();
  }, [loadRuns, loadReports]);

  useEffect(() => {
    if (dateTouched || reportIndex.length === 0) {
      return;
    }
    setTradeDate(dayjs(reportIndex[0].trade_date));
  }, [reportIndex, dateTouched]);

  useEffect(() => {
    if (!activeRunId) {
      return undefined;
    }
    let cancelled = false;
    const poll = async () => {
      try {
        const payload = await api.get(`/api/pipeline/runs/${activeRunId}`);
        if (cancelled) {
          return;
        }
        setDetail(payload);
        if (TERMINAL.has(payload.status)) {
          setActiveRunId(null);
          loadRuns();
          loadReports();
        }
      } catch (error) {
        if (!cancelled) {
          message.error(`读取运行进度失败：${errorText(error)}`);
          setActiveRunId(null);
        }
      }
    };
    poll();
    const timer = setInterval(poll, 2000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [activeRunId, loadRuns, loadReports]);

  useEffect(() => {
    const text = query.trim();
    if (!text) {
      setHits([]);
      return undefined;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      api
        .get("/api/symbols/search", { q: text, limit: 20 })
        .then((rows) => {
          if (!cancelled) {
            setHits(rows || []);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setHits([]);
          }
        });
    }, 300);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [query]);

  const trigger = async () => {
    setSubmitting(true);
    try {
      const payload = await api.post("/api/pipeline/runs", {
        trade_date: tradeDate.format("YYYY-MM-DD"),
        mode,
        force,
      });
      message.success(`已触发 ${payload.trade_date} 日终运行 #${payload.run_id}`);
      setDetail(null);
      setActiveRunId(payload.run_id);
      await loadRuns();
    } catch (error) {
      message.error(`触发失败：${errorText(error)}`);
    } finally {
      setSubmitting(false);
    }
  };

  const abandon = async (runId) => {
    try {
      await api.post(`/api/pipeline/runs/${runId}/abandon`);
      message.success(`运行 #${runId} 已标记为失败（进程未终止）`);
      await loadRuns();
    } catch (error) {
      message.error(`标记失败：${errorText(error)}`);
    }
  };

  const download = async (kind, date) => {
    try {
      await downloadPdf(`/api/reports/${kind}`, {
        params: { date },
        filename: `${kind}-${date}.pdf`,
      });
    } catch (error) {
      message.error(`下载 ${kind} 报表失败：${errorText(error)}`);
    }
  };

  const activeRun = useMemo(
    () => detail || runs.find((item) => item.run_id === activeRunId) || null,
    [detail, runs, activeRunId]
  );

  const columns = [
    {
      title: "运行",
      dataIndex: "run_id",
      width: 170,
      render: (_, record) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>#{record.run_id}</Typography.Text>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {record.trade_date} · {record.mode}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 100,
      render: (status) => statusTag(status),
    },
    {
      title: "耗时",
      width: 90,
      render: (_, record) => durationText(record, Date.now()),
    },
    {
      title: "开始",
      dataIndex: "started_at",
      width: 130,
      render: (value) => formatTime(value),
    },
    {
      title: "步骤",
      dataIndex: "steps_summary",
      render: (summary) => {
        const entries = Object.entries(summary || {});
        if (entries.length === 0) {
          return <Typography.Text type="secondary">无步骤记录</Typography.Text>;
        }
        return (
          <Space wrap size={4}>
            {entries.map(([name, status]) => (
              <Tag key={name} color={STEP_COLORS[status] || "default"}>
                {name}:{status}
              </Tag>
            ))}
          </Space>
        );
      },
    },
    {
      title: "错误",
      dataIndex: "error",
      render: (error) =>
        error ? (
          <Typography.Text type="danger" ellipsis={{ tooltip: error }} style={{ maxWidth: 240 }}>
            {error}
          </Typography.Text>
        ) : (
          "-"
        ),
    },
    {
      title: "操作",
      width: 110,
      render: (_, record) =>
        record.status === "running" ? (
          <Popconfirm
            title="仅把状态标记为 failed，不会终止后台进程"
            onConfirm={() => abandon(record.run_id)}
          >
            <Button size="small" danger>
              abandon
            </Button>
          </Popconfirm>
        ) : (
          <Button
            size="small"
            type="link"
            onClick={() => navigate(`/decision?date=${record.trade_date}`)}
          >
            仪表盘
          </Button>
        ),
    },
  ];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Card size="small" title="触发日终主链路">
        <Space wrap align="center">
          <DatePicker
            value={tradeDate}
            onChange={(value) => {
              setDateTouched(true);
              setTradeDate(value || dayjs());
            }}
            allowClear={false}
          />
          <Select
            value={mode}
            onChange={setMode}
            style={{ width: 140 }}
            options={[
              { value: "manual", label: "manual" },
              { value: "scheduled", label: "scheduled" },
            ]}
          />
          <Checkbox checked={force} onChange={(event) => setForce(event.target.checked)}>
            非交易日强制
          </Checkbox>
          <Button
            type="primary"
            loading={submitting}
            disabled={Boolean(activeRunId)}
            onClick={trigger}
          >
            {activeRunId ? "运行中…" : "运行"}
          </Button>
          {activeRunId ? (
            <Typography.Text type="secondary">当前运行 #{activeRunId}</Typography.Text>
          ) : null}
        </Space>
      </Card>

      {activeRun ? (
        <Card
          size="small"
          title={
            <Space>
              <span>运行 #{activeRun.run_id}</span>
              {statusTag(activeRun.status)}
              <Typography.Text type="secondary">{activeRun.trade_date}</Typography.Text>
            </Space>
          }
        >
          <Space direction="vertical" size={8} style={{ width: "100%" }}>
            <StepProgress steps={activeRun.steps} />
            {activeRun.error ? (
              <Alert type="error" showIcon message={activeRun.error} />
            ) : null}
          </Space>
        </Card>
      ) : null}

      <Row gutter={16}>
        <Col xs={24} lg={16}>
          <Card
            size="small"
            title="最近运行"
            extra={
              <Button size="small" onClick={loadRuns} loading={loadingRuns}>
                刷新
              </Button>
            }
          >
            <Table
              size="small"
              rowKey="run_id"
              loading={loadingRuns}
              dataSource={runs}
              columns={columns}
              pagination={false}
              scroll={{ x: 900 }}
              locale={{ emptyText: <Empty description="暂无运行记录" /> }}
            />
          </Card>
        </Col>
        <Col xs={24} lg={8}>
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Card size="small" title="代码 / 名称搜索">
              <Input.Search
                value={query}
                allowClear
                placeholder="600519 / 茅台 / 别名"
                onChange={(event) => setQuery(event.target.value)}
              />
              <List
                size="small"
                style={{ marginTop: 8 }}
                dataSource={hits}
                locale={{ emptyText: query ? "无匹配" : "输入代码或名称" }}
                renderItem={(hit) => (
                  <List.Item
                    style={{ cursor: "pointer" }}
                    onClick={() => navigate(`/signals?symbol=${hit.symbol}`)}
                  >
                    <Space>
                      <Typography.Text strong>{hit.symbol}</Typography.Text>
                      <span>{hit.name}</span>
                      <Tag>{hit.board || "未提供"}</Tag>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        {hit.matched_by}
                      </Typography.Text>
                    </Space>
                  </List.Item>
                )}
              />
            </Card>

            <Card
              size="small"
              title="最近报告"
              extra={
                <Button size="small" onClick={loadReports}>
                  刷新
                </Button>
              }
            >
              <Table
                size="small"
                rowKey="trade_date"
                dataSource={reportIndex}
                pagination={false}
                locale={{ emptyText: <Empty description="暂无报告" /> }}
                columns={[
                  { title: "日期", dataIndex: "trade_date", width: 110 },
                  {
                    title: "决策",
                    dataIndex: "has_decision",
                    width: 70,
                    render: (flag, record) =>
                      flag ? (
                        <Button
                          size="small"
                          type="link"
                          style={{ padding: 0 }}
                          onClick={() => navigate(`/decision?date=${record.trade_date}`)}
                        >
                          查看
                        </Button>
                      ) : (
                        <Typography.Text type="secondary">-</Typography.Text>
                      ),
                  },
                  {
                    title: "周报",
                    dataIndex: "has_weekly",
                    width: 60,
                    render: (flag, record) =>
                      flag ? (
                        <Button
                          size="small"
                          type="link"
                          style={{ padding: 0 }}
                          onClick={() => download("weekly", record.trade_date)}
                        >
                          PDF
                        </Button>
                      ) : (
                        <Typography.Text type="secondary">-</Typography.Text>
                      ),
                  },
                  {
                    title: "月报",
                    dataIndex: "has_monthly",
                    width: 60,
                    render: (flag, record) =>
                      flag ? (
                        <Button
                          size="small"
                          type="link"
                          style={{ padding: 0 }}
                          onClick={() => download("monthly", record.trade_date)}
                        >
                          PDF
                        </Button>
                      ) : (
                        <Typography.Text type="secondary">-</Typography.Text>
                      ),
                  },
                ]}
              />
            </Card>
          </Space>
        </Col>
      </Row>
    </Space>
  );
}
