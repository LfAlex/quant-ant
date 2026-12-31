import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { Alert, Button, Card, Progress, Space, Table, Tag, Tooltip, Typography, message } from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { errorText, labCampaigns, labPublishes, labUsage } from "../api.js";
import {
  budgetColor,
  budgetItems,
  campaignStatus,
  formatTime,
  latestPublishByCampaign,
} from "../labShared.js";

import { NewResearch } from "./LabIterations.jsx";

const { Text } = Typography;

export function BudgetBars({ budget, usage }) {
  const items = budgetItems(budget, usage);
  if (!items.length) {
    return <Text type="secondary">未设预算</Text>;
  }
  return (
    <Space direction="vertical" size={2} style={{ width: "100%", minWidth: 180 }}>
      {items.map((item) => (
        <div key={item.key}>
          <div className="lab-budget-line">
            <Text type="secondary" style={{ fontSize: 12 }}>
              {item.label}
            </Text>
            <Text style={{ fontSize: 12 }}>
              {numText(item.used)}/{numText(item.limit)}
            </Text>
          </div>
          <Progress
            percent={Math.min(100, Math.round(item.ratio * 1000) / 10)}
            size="small"
            strokeColor={budgetColor(item.ratio)}
            format={(value) => `${value.toFixed(1)}%`}
          />
        </div>
      ))}
    </Space>
  );
}

function numText(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "-";
  return Number.isInteger(number) ? String(number) : number.toFixed(1);
}

export default function LabCampaignsPage() {
  const navigate = useNavigate();
  const [state, setState] = useState({
    loading: true,
    error: null,
    campaigns: [],
    usage: [],
    publishes: [],
  });

  const load = useCallback(async () => {
    setState((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const [campaignData, usageData, publishData] = await Promise.all([
        labCampaigns({ limit: 200 }),
        labUsage(),
        labPublishes({ limit: 200 }),
      ]);
      setState({
        loading: false,
        error: null,
        campaigns: campaignData?.items || [],
        usage: usageData?.items || [],
        publishes: publishData?.items || [],
      });
    } catch (error) {
      setState((prev) => ({ ...prev, loading: false, error }));
      if (error?.status !== 503) {
        message.error(errorText(error));
      }
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const latestPublish = useMemo(
    () => latestPublishByCampaign(state.publishes),
    [state.publishes]
  );

  const columns = [
    {
      title: "名称",
      dataIndex: "name",
      width: 190,
      fixed: "left",
      render: (value, record) => (
        <Typography.Link onClick={() => navigate(`/lab/campaigns/${record.campaign_id}`)}>
          {value}
        </Typography.Link>
      ),
    },
    {
      title: "基线策略",
      dataIndex: "base_strategy_name",
      width: 190,
      render: (value, record) => (
        <Space size={4} wrap>
          <Text>{value || "-"}</Text>
          {record.base_version ? <Tag>v{record.base_version}</Tag> : null}
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 100,
      render: (value) => {
        const info = campaignStatus(value);
        return <Tag color={info.color}>{info.text}</Tag>;
      },
    },
    {
      title: "预算用量",
      key: "budget",
      width: 230,
      render: (_, record) => <BudgetBars budget={record.budget} usage={record.usage} />,
    },
    {
      title: "当前代",
      key: "generation",
      width: 140,
      render: (_, record) => {
        if (!record.current_generation_no) return <Text type="secondary">-</Text>;
        return (
          <Space direction="vertical" size={0}>
            <Text strong>第 {record.current_generation_no} 代</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              候选 {record.trial_count} · 已评分 {record.scored_count}
            </Text>
          </Space>
        );
      },
    },
    {
      title: "最近发布",
      key: "publish",
      width: 190,
      render: (_, record) => {
        const publish = latestPublish.get(record.campaign_id);
        if (!publish) return <Text type="secondary">-</Text>;
        return (
          <Tooltip title={`发布人 ${publish.published_by || "-"}`}>
            <Space direction="vertical" size={0}>
              <Text>
                v{publish.from_version ?? "-"} → v{publish.to_version ?? "-"}{" "}
                <Tag color={publish.status === "active" ? "success" : "default"}>
                  {publish.status || "-"}
                </Tag>
              </Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {formatTime(publish.published_at)}
              </Text>
            </Space>
          </Tooltip>
        );
      },
    },
  ];

  if (state.error?.status === 503) {
    return (
      <div className="page-stack">
        <Alert
          type="warning"
          showIcon
          message="AI 研究未开启"
          description="服务端总开关 QUANT_RESEARCH_AI_ENABLED 未开启，研究项目暂不可用。"
        />
      </div>
    );
  }

  return (
    <div className="page-stack">
      {state.error ? (
        <Alert
          type="error"
          showIcon
          message="研究项目加载失败"
          description={errorText(state.error)}
          action={<Button size="small" onClick={load}>重试</Button>}
        />
      ) : null}
      <Card
        title="研究项目"
        extra={(
          <Space>
            <NewResearch />
            <Button icon={<ReloadOutlined />} onClick={load} loading={state.loading}>
              刷新
            </Button>
          </Space>
        )}
      >
        <Table
          rowKey="campaign_id"
          size="middle"
          loading={state.loading}
          dataSource={state.campaigns}
          columns={columns}
          scroll={{ x: 1040 }}
          pagination={{ defaultPageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
          locale={{ emptyText: "还没有研究项目" }}
        />
      </Card>
    </div>
  );
}
