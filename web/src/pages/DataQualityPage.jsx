import { useCallback, useEffect, useMemo, useState } from "react";
import { Button, Card, Empty, Space, Spin, Table, Tag, Typography, message } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { dataQuality, errorText } from "../api.js";

const { Text } = Typography;

const STATUS_META = {
  ok: { color: "green", label: "正常" },
  warn: { color: "orange", label: "警告" },
  fail: { color: "red", label: "异常" },
  skip: { color: "default", label: "跳过" },
};

const OVERALL_META = {
  ok: { color: "green", label: "数据健康" },
  warn: { color: "orange", label: "需要关注" },
  fail: { color: "red", label: "存在异常" },
};

function StatusTag({ status }) {
  const meta = STATUS_META[status] || STATUS_META.skip;
  return <Tag color={meta.color}>{meta.label}</Tag>;
}

function formatStamp(value) {
  if (!value) return "-";
  if (value.includes("T")) {
    const parsed = dayjs(value);
    if (parsed.isValid()) return parsed.format("MM-DD HH:mm");
  }
  return value;
}

export default function DataQualityPage() {
  const [report, setReport] = useState(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setReport(await dataQuality());
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const groups = useMemo(() => {
    if (!report) return [];
    const labels = report.categories || {};
    return Object.entries(labels)
      .map(([key, label]) => ({
        key,
        label,
        checks: (report.checks || []).filter((check) => check.category === key),
      }))
      .filter((group) => group.checks.length > 0);
  }, [report]);

  const columns = [
    {
      title: "检查项",
      dataIndex: "name",
      width: 160,
      render: (value, record) => (
        <Space direction="vertical" size={0}>
          <Text strong>{value}</Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {record.key}
          </Text>
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 90,
      render: (value) => <StatusTag status={value} />,
    },
    {
      title: "说明",
      dataIndex: "detail",
      render: (value) => (
        <Typography.Paragraph
          style={{ marginBottom: 0, whiteSpace: "pre-wrap" }}
          ellipsis={{ rows: 2, tooltip: value }}
        >
          {value}
        </Typography.Paragraph>
      ),
    },
    {
      title: "最新 / 期望",
      width: 190,
      render: (_, record) =>
        record.latest || record.expected ? (
          <Text type="secondary" style={{ fontSize: 12 }}>
            {formatStamp(record.latest)} / {formatStamp(record.expected)}
          </Text>
        ) : null,
    },
  ];

  if (loading && !report) {
    return (
      <div className="page-stack">
        <Card>
          <Spin />
        </Card>
      </div>
    );
  }

  const summary = report?.summary || { status: "ok", ok: 0, warn: 0, fail: 0, skip: 0 };
  const overall = OVERALL_META[summary.status] || OVERALL_META.ok;

  return (
    <div className="page-stack">
      <Card>
        <Space wrap size={16} align="center">
          <Typography.Title level={4} style={{ margin: 0 }}>
            数据质量
          </Typography.Title>
          <Tag color={overall.color}>{overall.label}</Tag>
          <Text type="secondary">数据日 {report?.trade_date || "-"}</Text>
          <Text type="secondary">
            正常 {summary.ok} · 警告 {summary.warn} · 异常 {summary.fail} · 跳过{" "}
            {summary.skip}
          </Text>
          {report?.generated_at ? (
            <Text type="secondary">
              体检于 {dayjs(report.generated_at).format("MM-DD HH:mm")}
            </Text>
          ) : null}
          <Button icon={<ReloadOutlined />} loading={loading} onClick={load}>
            重新体检
          </Button>
        </Space>
      </Card>
      {groups.length === 0 ? (
        <Card>
          <Empty description="没有体检结果" />
        </Card>
      ) : (
        groups.map((group) => (
          <Card key={group.key} title={group.label} size="small">
            <Table
              rowKey="key"
              size="small"
              dataSource={group.checks}
              columns={columns}
              pagination={false}
            />
          </Card>
        ))
      )}
    </div>
  );
}
