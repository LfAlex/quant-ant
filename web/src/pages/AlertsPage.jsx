import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Badge,
  Button,
  Card,
  Empty,
  Select,
  Space,
  Switch,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import { CheckOutlined, ReloadOutlined, ThunderboltOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import {
  alertRules,
  alertSubscriptions,
  alerts,
  errorText,
  readAlert,
  readAllAlerts,
  runAlertRules,
  updateAlertRule,
  updateAlertSubscriptions,
} from "../api.js";

const { Text } = Typography;

const KIND_LABELS = {
  strategy_health: "策略健康",
  data_quality: "数据质量",
  task: "任务",
  social: "舆情",
  system: "系统",
};

const KIND_OPTIONS = Object.entries(KIND_LABELS).map(([value, label]) => ({ value, label }));

const CHANNEL_LABELS = {
  dingtalk: "钉钉",
  wecom: "企业微信",
  feishu: "飞书",
  telegram: "Telegram",
  email: "邮件",
  webhook: "Webhook",
};

const SEVERITY_META = {
  info: { color: "blue", label: "提示" },
  warning: { color: "orange", label: "警告" },
  critical: { color: "red", label: "严重" },
};

const SEVERITY_OPTIONS = Object.entries(SEVERITY_META).map(([value, meta]) => ({
  value,
  label: meta.label,
}));

function sourceLink(record) {
  if (record.kind === "strategy_health") {
    const portfolioId = record.payload?.portfolio_id;
    return portfolioId ? `/portfolio?id=${portfolioId}` : null;
  }
  return null;
}

function AlertList() {
  const [rows, setRows] = useState([]);
  const [unread, setUnread] = useState(0);
  const [loading, setLoading] = useState(true);
  const [filters, setFilters] = useState({ kind: undefined, severity: undefined, unread: false });

  const load = useCallback(async (next = filters) => {
    setLoading(true);
    try {
      const data = await alerts({
        kind: next.kind,
        severity: next.severity,
        unread: next.unread ? true : undefined,
        limit: 100,
      });
      setRows(data.items || []);
      setUnread(data.unread || 0);
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, [filters]);

  useEffect(() => {
    load(filters);
  }, [load, filters]);

  const markRead = async (record) => {
    try {
      await readAlert(record.alert_id);
      await load();
    } catch (error) {
      message.error(errorText(error));
    }
  };

  const markAll = async () => {
    try {
      const result = await readAllAlerts();
      message.success(`已标记 ${result.updated} 条为已读`);
      await load();
    } catch (error) {
      message.error(errorText(error));
    }
  };

  const columns = [
    {
      title: "时间",
      dataIndex: "created_at",
      width: 150,
      render: (value) => dayjs(value).format("MM-DD HH:mm"),
    },
    {
      title: "级别",
      dataIndex: "severity",
      width: 90,
      render: (value) => {
        const meta = SEVERITY_META[value] || SEVERITY_META.info;
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: "类型",
      dataIndex: "kind",
      width: 110,
      render: (value) => KIND_LABELS[value] || value,
    },
    {
      title: "内容",
      dataIndex: "title",
      render: (value, record) => {
        const href = sourceLink(record);
        return (
          <Space direction="vertical" size={2}>
            {href ? (
              <Link to={href}>{value}</Link>
            ) : (
              <Text strong={!record.read_at}>{value}</Text>
            )}
            {record.trade_date ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                数据日 {record.trade_date}
              </Text>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "状态",
      dataIndex: "read_at",
      width: 80,
      render: (value) => (value ? <Tag>已读</Tag> : <Badge status="processing" text="未读" />),
    },
    {
      title: "操作",
      width: 100,
      render: (_, record) =>
        record.read_at ? null : (
          <Button size="small" icon={<CheckOutlined />} onClick={() => markRead(record)}>
            已读
          </Button>
        ),
    },
  ];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Space wrap size={12}>
        <Badge count={unread} overflowCount={99}>
          <Text type="secondary">未读</Text>
        </Badge>
        <Select
          allowClear
          placeholder="类型"
          style={{ width: 140 }}
          value={filters.kind}
          options={KIND_OPTIONS}
          onChange={(value) => setFilters((prev) => ({ ...prev, kind: value }))}
        />
        <Select
          allowClear
          placeholder="级别"
          style={{ width: 120 }}
          value={filters.severity}
          options={SEVERITY_OPTIONS}
          onChange={(value) => setFilters((prev) => ({ ...prev, severity: value }))}
        />
        <Space size={4}>
          <Switch
            checked={filters.unread}
            onChange={(checked) => setFilters((prev) => ({ ...prev, unread: checked }))}
          />
          <Text>只看未读</Text>
        </Space>
        <Button icon={<ReloadOutlined />} onClick={() => load()}>
          刷新
        </Button>
        <Button onClick={markAll} disabled={unread === 0}>
          全部已读
        </Button>
      </Space>
      <Table
        rowKey="alert_id"
        size="small"
        loading={loading}
        dataSource={rows}
        columns={columns}
        expandable={{
          expandedRowRender: (record) => (
            <Space direction="vertical" size={4} style={{ padding: "4px 0" }}>
              <Text style={{ whiteSpace: "pre-wrap" }}>{record.body || "无详细内容"}</Text>
              {Object.keys(record.payload || {}).length > 0 ? (
                <Text type="secondary" code style={{ whiteSpace: "pre-wrap" }}>
                  {JSON.stringify(record.payload, null, 2)}
                </Text>
              ) : null}
            </Space>
          ),
        }}
        pagination={{ defaultPageSize: 20, hideOnSinglePage: true }}
        locale={{ emptyText: <Empty description="没有符合条件的提醒" /> }}
      />
    </Space>
  );
}

function RuleSettings() {
  const [rules, setRules] = useState([]);
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setRules(await alertRules());
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const toggle = async (record, enabled) => {
    setRules((prev) =>
      prev.map((item) => (item.rule_key === record.rule_key ? { ...item, enabled } : item))
    );
    try {
      const updated = await updateAlertRule(record.rule_key, enabled);
      setRules((prev) =>
        prev.map((item) => (item.rule_key === updated.rule_key ? updated : item))
      );
      message.success(`${record.name}已${enabled ? "启用" : "停用"}`);
    } catch (error) {
      setRules((prev) =>
        prev.map((item) =>
          item.rule_key === record.rule_key ? { ...item, enabled: record.enabled } : item
        )
      );
      message.error(errorText(error));
    }
  };

  const run = async () => {
    setRunning(true);
    try {
      const result = await runAlertRules();
      message.success(
        `检查 ${result.evaluated} 条，新增 ${result.emitted} 条，去重跳过 ${result.skipped} 条`
      );
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setRunning(false);
    }
  };

  const columns = [
    {
      title: "规则",
      dataIndex: "name",
      render: (value, record) => (
        <Space direction="vertical" size={0}>
          <Text strong>{value}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {record.rule_key}
          </Text>
        </Space>
      ),
    },
    {
      title: "告警类型",
      dataIndex: "kind",
      width: 110,
      render: (value) => KIND_LABELS[value] || value,
    },
    {
      title: "级别",
      dataIndex: "severity",
      width: 90,
      render: (value) => {
        const meta = SEVERITY_META[value] || SEVERITY_META.info;
        return <Tag color={meta.color}>{meta.label}</Tag>;
      },
    },
    {
      title: "参数",
      dataIndex: "params",
      render: (value) => (
        <Text code style={{ fontSize: 12 }}>
          {JSON.stringify(value || {})}
        </Text>
      ),
    },
    {
      title: "启用",
      dataIndex: "enabled",
      width: 80,
      render: (value, record) => (
        <Switch size="small" checked={value} onChange={(checked) => toggle(record, checked)} />
      ),
    },
    {
      title: "更新时间",
      dataIndex: "updated_at",
      width: 150,
      render: (value) => (value ? dayjs(value).format("MM-DD HH:mm") : "-"),
    },
  ];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Space wrap size={12}>
        <Text type="secondary">
          规则每日随日终链路自动检查，也可手动立即检查；同一事件当天只提醒一次。
        </Text>
        <Button
          icon={<ThunderboltOutlined />}
          loading={running}
          onClick={run}
        >
          立即检查
        </Button>
        <Button icon={<ReloadOutlined />} onClick={load}>
          刷新
        </Button>
      </Space>
      <Table
        rowKey="rule_key"
        size="small"
        loading={loading}
        dataSource={rules}
        columns={columns}
        pagination={false}
        locale={{ emptyText: <Empty description="尚未配置告警规则" /> }}
      />
    </Space>
  );
}

function SubscriptionSettings() {
  const [data, setData] = useState(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setData(await alertSubscriptions());
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const save = async (kind, channels) => {
    setSaving(kind);
    try {
      const next = await updateAlertSubscriptions(kind, channels);
      setData(next);
      message.success(`${KIND_LABELS[kind] || kind}告警订阅已保存`);
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setSaving("");
    }
  };

  const available = (data?.available_channels || []).map((value) => ({
    value,
    label: CHANNEL_LABELS[value] || value,
  }));
  const rows = (data?.kinds || []).map((kind) => ({
    kind,
    channels: data?.subscriptions?.[kind] || [],
  }));

  const columns = [
    {
      title: "告警类型",
      dataIndex: "kind",
      width: 140,
      render: (value) => KIND_LABELS[value] || value,
    },
    {
      title: "外部推送通道",
      dataIndex: "channels",
      render: (value, record) => (
        <Select
          mode="multiple"
          allowClear
          placeholder="沿用默认路由"
          style={{ width: "100%", minWidth: 260 }}
          value={value}
          options={available}
          loading={saving === record.kind}
          onChange={(channels) => save(record.kind, channels)}
        />
      ),
    },
  ];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      {!loading && available.length === 0 ? (
        <Alert
          type="warning"
          showIcon
          message="尚未配置任何外部通知通道"
          description="在服务端 .env 配置钉钉/企业微信/飞书/Telegram/邮件/Webhook 任一道道后，这里才能选择订阅。"
        />
      ) : (
        <Text type="secondary">
          站内提醒始终保留。未设置订阅时沿用默认通知路由；保存后该类告警只推送到勾选通道。
        </Text>
      )}
      <Table
        rowKey="kind"
        size="small"
        loading={loading}
        dataSource={rows}
        columns={columns}
        pagination={false}
      />
    </Space>
  );
}

export default function AlertsPage() {
  return (
    <div className="page-stack">
      <Card>
        <Typography.Title level={4} style={{ marginTop: 0 }}>
          提醒中心
        </Typography.Title>
        <Tabs
          defaultActiveKey="list"
          items={[
            { key: "list", label: "提醒列表", children: <AlertList /> },
            { key: "rules", label: "规则", children: <RuleSettings /> },
            { key: "subscriptions", label: "订阅", children: <SubscriptionSettings /> },
          ]}
        />
      </Card>
    </div>
  );
}
