import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  Input,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { api, errorText } from "../api.js";

const GRADE_COLORS = { A: "green", B: "orange", C: "red" };
const STATUS_COLORS = { supported: "green", degraded: "orange", not_supported: "default" };
const STATUS_TEXT = { supported: "可用", degraded: "降级", not_supported: "未支持" };

export function libraryStatusText(status) {
  return STATUS_TEXT[status] || status || "-";
}

export function libraryGradeLabel(grade) {
  return `${grade} 级`;
}

function searchText(entry) {
  return [
    entry.strategy_id,
    entry.name,
    ...(entry.config_names || []),
    ...(entry.factor_names || []),
    ...(entry.params || []),
    ...(entry.data_deps || []),
  ]
    .join(" ")
    .toLowerCase();
}

export function filterLibraryEntries(entries, { grade, status, query } = {}) {
  const q = (query || "").trim().toLowerCase();
  return (entries || []).filter((entry) => {
    if (grade && entry.grade !== grade) {
      return false;
    }
    if (status && entry.status !== status) {
      return false;
    }
    return !q || searchText(entry).includes(q);
  });
}

export function formatBacktestSummary(summary) {
  if (!summary) {
    return "—";
  }
  if (summary.error) {
    return `失败：${summary.error}`;
  }
  const parts = [];
  if (summary.total_return !== null && summary.total_return !== undefined) {
    parts.push(`收益 ${(Number(summary.total_return) * 100).toFixed(2)}%`);
  }
  if (summary.max_drawdown !== null && summary.max_drawdown !== undefined) {
    parts.push(`回撤 ${(Number(summary.max_drawdown) * 100).toFixed(2)}%`);
  }
  if (summary.n_trades !== null && summary.n_trades !== undefined) {
    parts.push(`${summary.n_trades} 笔`);
  }
  if (summary.status && !["done", "completed", "success"].includes(summary.status)) {
    parts.push(summary.status);
  }
  return parts.length > 0 ? parts.join(" · ") : "—";
}

function dependencyTags(entry) {
  return (entry.data_deps || []).map((dep) => {
    const missing = dep.includes("缺失");
    return (
      <Tag key={dep} color={missing ? "red" : "blue"}>
        {dep}
      </Tag>
    );
  });
}

function paramTags(entry) {
  if (!entry.params || entry.params.length === 0) {
    return <Typography.Text type="secondary">—</Typography.Text>;
  }
  return (
    <Space size={[4, 4]} wrap>
      {entry.params.map((key) => (
        <Tag key={key}>{key}</Tag>
      ))}
    </Space>
  );
}

function expandableRow(entry) {
  return (
    <Descriptions size="small" column={2} bordered>
      <Descriptions.Item label="评级" span={1}>
        <Tag color={GRADE_COLORS[entry.grade]}>{libraryGradeLabel(entry.grade)}</Tag>
      </Descriptions.Item>
      <Descriptions.Item label="状态" span={1}>
        <Tag color={STATUS_COLORS[entry.status]}>{libraryStatusText(entry.status)}</Tag>
        {entry.degraded_reason ? (
          <Typography.Text type="secondary">（{entry.degraded_reason}）</Typography.Text>
        ) : null}
      </Descriptions.Item>
      <Descriptions.Item label="入场时点" span={1}>
        {entry.entry_timing === "close_next_open" ? "收盘信号次日开盘" : entry.entry_timing}
      </Descriptions.Item>
      <Descriptions.Item label="依赖字段" span={1}>
        {(entry.required_fields || []).join("、") || "—"}
      </Descriptions.Item>
      <Descriptions.Item label="信号因子" span={2}>
        {(entry.factor_names || []).length > 0
          ? (entry.factor_names || []).map((name) => <Tag key={name}>{name}</Tag>)
          : "无（不产生自动信号）"}
      </Descriptions.Item>
      <Descriptions.Item label="参数键" span={2}>
        {paramTags(entry)}
      </Descriptions.Item>
      <Descriptions.Item label="关联配置" span={2}>
        {(entry.config_names || []).length > 0 ? (entry.config_names || []).join("、") : "—"}
      </Descriptions.Item>
      <Descriptions.Item label="说明" span={2}>
        {entry.note || "—"}
      </Descriptions.Item>
    </Descriptions>
  );
}

const COLUMNS = [
  {
    title: "编号",
    dataIndex: "strategy_id",
    width: 70,
    render: (value) => <Typography.Text strong>{value}</Typography.Text>,
  },
  { title: "战法", dataIndex: "name", width: 190 },
  {
    title: "分级",
    dataIndex: "grade",
    width: 80,
    filters: [
      { text: "A 级（日线可自动）", value: "A" },
      { text: "B 级（需分时/人工）", value: "B" },
      { text: "C 级（规则未闭合）", value: "C" },
    ],
    onFilter: (value, record) => record.grade === value,
    render: (value) => <Tag color={GRADE_COLORS[value]}>{libraryGradeLabel(value)}</Tag>,
  },
  {
    title: "状态",
    dataIndex: "status",
    width: 90,
    filters: [
      { text: "可用", value: "supported" },
      { text: "降级", value: "degraded" },
      { text: "未支持", value: "not_supported" },
    ],
    onFilter: (value, record) => record.status === value,
    render: (value, record) => (
      <Tooltip title={record.degraded_reason || null}>
        <Tag color={STATUS_COLORS[value]}>{libraryStatusText(value)}</Tag>
      </Tooltip>
    ),
  },
  {
    title: "数据依赖",
    dataIndex: "data_deps",
    width: 240,
    render: (_, record) => <Space size={[4, 4]} wrap>{dependencyTags(record)}</Space>,
  },
  {
    title: "参数",
    dataIndex: "params",
    width: 190,
    render: (_, record) => paramTags(record),
  },
  {
    title: "关联配置",
    dataIndex: "config_names",
    width: 170,
    render: (value) =>
      value && value.length > 0 ? value.join("、") : <Typography.Text type="secondary">—</Typography.Text>,
  },
  {
    title: "最近回测",
    dataIndex: "last_backtest",
    width: 190,
    render: (value) => (
      <Typography.Text type={value?.error ? "danger" : undefined}>
        {formatBacktestSummary(value)}
      </Typography.Text>
    ),
  },
];

export default function StrategyLibraryPage() {
  const [templates, setTemplates] = useState([]);
  const [selected, setSelected] = useState(null);
  const [draftName, setDraftName] = useState("");
  const createDraft = async () => {
    try {
      await api.post("/api/strategies?status=draft", { ...selected.config, name: draftName.trim() });
      message.success("已创建策略草稿");
      setSelected(null);
      setDraftName("");
    } catch (error) {
      message.error(errorText(error));
    }
  };
  const [payload, setPayload] = useState(null);
  const [params, setParams] = useState([]);
  const [loading, setLoading] = useState(false);
  const [grade, setGrade] = useState(null);
  const [status, setStatus] = useState(null);
  const [query, setQuery] = useState("");

  useEffect(() => {
    api.get("/api/strategy-templates").then(setTemplates).catch((error) => message.error(errorText(error)));
    setLoading(true);
    Promise.all([api.get("/api/strategy-library"), api.get("/api/strategy/params")])
      .then(([library, paramRows]) => {
        setPayload(library);
        setParams(paramRows);
      })
      .catch((error) => message.error(`加载战法库失败：${errorText(error)}`))
      .finally(() => setLoading(false));
  }, []);

  const entries = payload?.entries || [];
  const visible = useMemo(
    () => filterLibraryEntries(entries, { grade, status, query }),
    [entries, grade, status, query]
  );
  const summary = payload?.summary;

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Card title="从模板创建策略">
        <Space wrap>
          <Select placeholder="选择模板" style={{ width: 240 }} value={selected?.name}
            options={templates.map(item => ({
              value: item.name,
              label: item.name + (item.missing.length ? " · 待新增 " + item.missing.join("、") : " · " + item.style),
              disabled: !item.config,
            }))}
            onChange={name => {
              const item = templates.find(entry => entry.name === name);
              setSelected(item);
              setDraftName(item.config.name);
            }} />
          <Input placeholder="新策略名称" value={draftName} onChange={event => setDraftName(event.target.value)} />
          <Button disabled={!selected?.config || !draftName.trim()} onClick={createDraft}>创建草稿</Button>
        </Space>
      </Card>
      <Card>
        <Row gutter={16}>
          <Col span={4}>
            <Statistic title="战法总数" value={summary?.total ?? 0} />
          </Col>
          <Col span={4}>
            <Statistic title="可用" value={summary?.supported ?? 0} valueStyle={{ color: "#389e0d" }} />
          </Col>
          <Col span={4}>
            <Statistic title="降级" value={summary?.degraded ?? 0} valueStyle={{ color: "#d46b08" }} />
          </Col>
          <Col span={4}>
            <Statistic title="未支持" value={summary?.not_supported ?? 0} />
          </Col>
          <Col span={8}>
            <Descriptions size="small" column={3}>
              <Descriptions.Item label="A 级">{summary?.by_grade?.A ?? 0}</Descriptions.Item>
              <Descriptions.Item label="B 级">{summary?.by_grade?.B ?? 0}</Descriptions.Item>
              <Descriptions.Item label="C 级">{summary?.by_grade?.C ?? 0}</Descriptions.Item>
            </Descriptions>
          </Col>
        </Row>
      </Card>

      <Alert
        type="info"
        showIcon
        message="只喂日线能自动运行的只有 A 层；B 层为日线降级或未支持；C/C′ 不产生自动信号。"
        description={
          params.length > 0
            ? `参数中心共 ${params.length} 项，阈值改动以参数中心为单一来源。`
            : null
        }
      />

      <Card>
        <Space wrap style={{ marginBottom: 12 }}>
          <Input.Search
            allowClear
            placeholder="搜索编号/战法/因子/参数"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
            style={{ width: 260 }}
          />
          <Select
            allowClear
            placeholder="评级"
            value={grade}
            onChange={setGrade}
            style={{ width: 140 }}
            options={[
              { value: "A", label: "A 级" },
              { value: "B", label: "B 级" },
              { value: "C", label: "C 级" },
            ]}
          />
          <Select
            allowClear
            placeholder="状态"
            value={status}
            onChange={setStatus}
            style={{ width: 140 }}
            options={[
              { value: "supported", label: "可用" },
              { value: "degraded", label: "降级" },
              { value: "not_supported", label: "未支持" },
            ]}
          />
          <Typography.Text type="secondary">当前 {visible.length} 条</Typography.Text>
        </Space>
        <Table
          rowKey="strategy_id"
          size="small"
          loading={loading}
          columns={COLUMNS}
          dataSource={visible}
          pagination={false}
          scroll={{ x: 1200 }}
          locale={{ emptyText: <Empty description="没有匹配的战法" /> }}
          expandable={{ expandedRowRender: expandableRow }}
        />
      </Card>
    </Space>
  );
}
