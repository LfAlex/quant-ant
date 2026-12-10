import { useCallback, useEffect, useState } from "react";
import {
  Button,
  Card,
  Col,
  Empty,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import {
  errorText,
  llmFeedbackDelete,
  llmFeedbackList,
  llmModelComparison,
} from "../api.js";
import StockLink from "../components/StockLink.jsx";

const { Text } = Typography;

const DAYS_OPTIONS = [7, 30, 90].map((value) => ({ value, label: `最近 ${value} 天` }));

const STATUS_COLORS = {
  ok: "blue",
  schema_error: "orange",
  llm_error: "red",
  fallback: "default",
  disabled: "default",
};

const FEEDBACK_META = {
  useful: { color: "success", label: "有用" },
  not_useful: { color: "error", label: "没用" },
};

function pct(value, digits = 1) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

function metricsColumns(showPrompt = false) {
  const columns = [
    {
      title: "模型",
      dataIndex: "model",
      render: (value) => <Text strong>{value || "-"}</Text>,
    },
  ];
  if (showPrompt) {
    columns.push({
      title: "Prompt",
      dataIndex: "prompt_hash",
      width: 110,
      render: (value) => (
        <Text code style={{ fontSize: 12 }}>
          {value ? String(value).slice(0, 10) : "-"}
        </Text>
      ),
    });
  }
  columns.push(
    {
      title: "分析数",
      dataIndex: "analyses",
      width: 90,
      sorter: (a, b) => a.analyses - b.analyses,
    },
    {
      title: "成功率",
      dataIndex: "ok_rate",
      width: 140,
      render: (value, record) => (
        <Space size={4}>
          <Text>{pct(value)}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {record.ok}/{record.analyses}
          </Text>
        </Space>
      ),
    },
    {
      title: "引用核对",
      dataIndex: "claim_pass_rate",
      width: 140,
      render: (value, record) =>
        record.claim_checks ? (
          <Space size={4}>
            <Text>{pct(value)}</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {record.claim_checks - record.claim_bad}/{record.claim_checks}
            </Text>
          </Space>
        ) : (
          "-"
        ),
    },
    {
      title: "T+N 命中",
      dataIndex: "hit_rate",
      width: 130,
      render: (value, record) =>
        record.outcome_settled ? (
          <Space size={4}>
            <Text>{pct(value)}</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {record.outcome_hits}/{record.outcome_settled}
            </Text>
          </Space>
        ) : (
          "-"
        ),
    },
    {
      title: "好评率",
      dataIndex: "useful_rate",
      width: 130,
      render: (value, record) =>
        record.feedback_total ? (
          <Space size={4}>
            <Text>{pct(value)}</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {record.feedback_useful}/{record.feedback_total}
            </Text>
          </Space>
        ) : (
          "-"
        ),
    },
    {
      title: "平均延迟",
      dataIndex: "avg_latency_ms",
      width: 100,
      render: (value) =>
        value === null || value === undefined ? "-" : `${Math.round(Number(value))} ms`,
    },
    {
      title: "Tokens",
      dataIndex: "tokens",
      width: 90,
    },
    {
      title: "最近生成",
      dataIndex: "last_at",
      width: 140,
      render: (value) => (value ? dayjs(value).format("MM-DD HH:mm") : "-"),
    },
  );
  return columns;
}

function ComparisonTables() {
  const [days, setDays] = useState(30);
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async (windowDays) => {
    setLoading(true);
    try {
      setData(await llmModelComparison({ days: windowDays }));
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load(days);
  }, [load, days]);

  const models = data?.models || [];
  const prompts = data?.prompts || [];
  const totals = models.reduce(
    (acc, item) => ({
      analyses: acc.analyses + item.analyses,
      ok: acc.ok + item.ok,
      hits: acc.hits + item.outcome_hits,
      settled: acc.settled + item.outcome_settled,
      useful: acc.useful + item.feedback_useful,
      feedback: acc.feedback + item.feedback_total,
    }),
    { analyses: 0, ok: 0, hits: 0, settled: 0, useful: 0, feedback: 0 }
  );

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Space wrap size={12}>
        <Select
          style={{ width: 140 }}
          value={days}
          options={DAYS_OPTIONS}
          onChange={setDays}
        />
        <Button icon={<ReloadOutlined />} onClick={() => load(days)}>
          刷新
        </Button>
        <Text type="secondary">
          统计窗口按分析生成时间；引用核对与 T+N 命中来自主键回验，反馈来自人工抽检。
        </Text>
      </Space>
      <Row gutter={16}>
        <Col xs={12} md={6}>
          <Statistic title="分析数" value={totals.analyses} />
        </Col>
        <Col xs={12} md={6}>
          <Statistic title="成功率" value={pct(totals.analyses ? totals.ok / totals.analyses : null)} />
        </Col>
        <Col xs={12} md={6}>
          <Statistic
            title="T+N 命中率"
            value={pct(totals.settled ? totals.hits / totals.settled : null)}
          />
        </Col>
        <Col xs={12} md={6}>
          <Statistic
            title="人工好评率"
            value={pct(totals.feedback ? totals.useful / totals.feedback : null)}
          />
        </Col>
      </Row>
      <div>
        <Text strong>按模型</Text>
        <Table
          rowKey="key"
          size="small"
          style={{ marginTop: 8 }}
          loading={loading}
          dataSource={models}
          columns={metricsColumns()}
          pagination={false}
          scroll={{ x: 1000 }}
          locale={{ emptyText: <Empty description="窗口内没有 AI 分析" /> }}
        />
      </div>
      <div>
        <Text strong>按模型 · Prompt 版本</Text>
        <Table
          rowKey="key"
          size="small"
          style={{ marginTop: 8 }}
          loading={loading}
          dataSource={prompts}
          columns={metricsColumns(true)}
          pagination={false}
          scroll={{ x: 1100 }}
          locale={{ emptyText: <Empty description="窗口内没有 AI 分析" /> }}
        />
      </div>
    </Space>
  );
}

function FeedbackList() {
  const [rows, setRows] = useState([]);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await llmFeedbackList({ limit: 100 });
      setRows(data.items || []);
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const clear = async (record) => {
    try {
      await llmFeedbackDelete(record.analysis_id);
      setRows((prev) => prev.filter((item) => item.analysis_id !== record.analysis_id));
      message.success("已撤销反馈");
    } catch (error) {
      message.error(errorText(error));
    }
  };

  const columns = [
    {
      title: "更新时间",
      dataIndex: "updated_at",
      width: 140,
      render: (value) => (value ? dayjs(value).format("MM-DD HH:mm") : "-"),
    },
    {
      title: "交易日",
      dataIndex: "trade_date",
      width: 110,
    },
    {
      title: "标的",
      dataIndex: "symbol",
      width: 170,
      render: (value) => <StockLink symbol={value} />,
    },
    {
      title: "模型",
      dataIndex: "model",
      width: 140,
      render: (value) => (
        <Text code style={{ fontSize: 12 }}>
          {value}
        </Text>
      ),
    },
    {
      title: "结论",
      dataIndex: "conclusion",
      width: 90,
      render: (value) => value || "-",
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 110,
      render: (value) => <Tag color={STATUS_COLORS[value] || "default"}>{value}</Tag>,
    },
    {
      title: "反馈",
      dataIndex: "verdict",
      width: 80,
      render: (value) => {
        const meta = FEEDBACK_META[value] || { color: "default", label: value };
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: "备注",
      dataIndex: "note",
      render: (value) => value || <Text type="secondary">-</Text>,
    },
    {
      title: "操作",
      width: 90,
      render: (_, record) => (
        <Button size="small" danger onClick={() => clear(record)}>
          撤销
        </Button>
      ),
    },
  ];

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      <Space wrap>
        <Text type="secondary">
          在决策仪表盘的 AI 分析卡里点「有用 / 没用」即生成反馈；反馈只用于对比看板，不影响信号与交易。
        </Text>
        <Button icon={<ReloadOutlined />} onClick={load}>
          刷新
        </Button>
      </Space>
      <Table
        rowKey="analysis_id"
        size="small"
        loading={loading}
        dataSource={rows}
        columns={columns}
        scroll={{ x: 1150 }}
        pagination={{ defaultPageSize: 20, hideOnSinglePage: true }}
        locale={{ emptyText: <Empty description="还没有人工反馈" /> }}
      />
    </Space>
  );
}

export default function AiReviewPage() {
  return (
    <div className="page-stack">
      <Card>
        <Typography.Title level={4} style={{ marginTop: 0 }}>
          AI 反馈与模型对比
        </Typography.Title>
        <Tabs
          defaultActiveKey="comparison"
          items={[
            { key: "comparison", label: "模型对比", children: <ComparisonTables /> },
            { key: "feedback", label: "人工反馈", children: <FeedbackList /> },
          ]}
        />
      </Card>
    </div>
  );
}
