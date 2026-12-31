import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  Popconfirm,
  Progress,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import {
  ArrowLeftOutlined,
  DownloadOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
  StopOutlined,
} from "@ant-design/icons";
import EChart from "../components/EChart.jsx";
import {
  downloadJson,
  errorText,
  labCampaign,
  labCampaignDiagnostics,
  labCampaignPause,
  labCampaignReport,
  labCampaignStart,
  labCampaignStop,
} from "../api.js";
import {
  budgetItems,
  campaignStatus,
  formatTime,
  metricSummary,
  num,
  pct,
  trialStatus,
  verdictInfo,
} from "../labShared.js";
import { Iterations } from "./LabIterations.jsx";

const { Text } = Typography;

export function MetricValue({ value, indeterminate, digits = 3 }) {
  if (value === null || value === undefined) {
    return <Tag color="default">{indeterminate ? "不可判定" : "-"}</Tag>;
  }
  return <Text strong>{num(value, digits)}</Text>;
}

export function GenerationStats({ generation, title = "代级统计" }) {
  if (!generation) {
    return <Empty description="还没有代次" image={Empty.PRESENTED_IMAGE_SIMPLE} />;
  }
  return (
    <div>
      <Row gutter={[12, 12]}>
        <Col xs={12} md={6}>
          <Statistic title="N_trial" value={generation.n_trial ?? 0} />
        </Col>
        <Col xs={12} md={6}>
          <Statistic
            title="N_eff"
            value={generation.n_eff ?? 0}
            formatter={() => (
              <MetricValue value={generation.n_eff} indeterminate={generation.n_eff_indeterminate} />
            )}
          />
        </Col>
        <Col xs={12} md={6}>
          <Statistic
            title="PBO"
            value={generation.pbo ?? 0}
            formatter={() => (
              <MetricValue value={generation.pbo} indeterminate={generation.pbo_indeterminate} />
            )}
          />
        </Col>
        <Col xs={12} md={6}>
          <Statistic
            title="样本判定"
            value={generation.determinate ? 1 : 0}
            formatter={() => (
              <Tag color={generation.determinate ? "success" : "warning"}>
                {generation.determinate ? "可判定" : "不可判定"}
              </Tag>
            )}
          />
        </Col>
      </Row>
      <Text type="secondary" style={{ fontSize: 12 }}>
        {title}：N_eff/PBO 为空表示样本或统计不足，界面显示“不可判定”而非 0。
      </Text>
    </div>
  );
}

export function DsrDistribution({ candidates }) {
  const ranked = useMemo(
    () => [...(candidates || [])].sort((left, right) => (left.rank ?? 9999) - (right.rank ?? 9999)),
    [candidates]
  );
  if (!ranked.length) {
    return <Empty description="本代没有候选" image={Empty.PRESENTED_IMAGE_SIMPLE} />;
  }
  const hasDsr = ranked.some((item) => item.dsr !== null && item.dsr !== undefined);
  if (!hasDsr) {
    return (
      <Empty
        description="DSR 全部不可判定：样本数或统计量不足"
        image={Empty.PRESENTED_IMAGE_SIMPLE}
      />
    );
  }
  const option = {
    tooltip: {
      trigger: "axis",
      formatter: (params) => {
        const point = params?.[0];
        const candidate = ranked[point?.dataIndex];
        if (!candidate) return "";
        const dsrText = candidate.dsr === null || candidate.dsr === undefined
          ? "不可判定"
          : num(candidate.dsr);
        return `候选 #${candidate.trial_id}<br/>DSR：${dsrText}`;
      },
    },
    grid: { left: 46, right: 16, top: 24, bottom: 36 },
    xAxis: {
      type: "category",
      data: ranked.map((item) => (item.rank ? `#${item.rank}` : `T${item.trial_id}`)),
      name: "排名",
    },
    yAxis: { type: "value", name: "DSR", min: 0, max: 1 },
    series: [
      {
        type: "bar",
        barMaxWidth: 28,
        data: ranked.map((item) => ({
          value: item.dsr ?? null,
          itemStyle: { color: item.indeterminate ? "#bfbfbf" : "#2f6fed" },
        })),
      },
    ],
  };
  const undetermined = ranked.filter((item) => item.indeterminate);
  return (
    <div>
      <EChart option={option} height={240} />
      {undetermined.length ? (
        <Text type="secondary" style={{ fontSize: 12 }}>
          灰色/缺柱为不可判定候选：
          {undetermined.map((item) => `#${item.trial_id}`).join("、")}
        </Text>
      ) : null}
    </div>
  );
}

export function FailureClusters({ diagnostics }) {
  if (!diagnostics) {
    return <Empty description="暂无诊断数据" image={Empty.PRESENTED_IMAGE_SIMPLE} />;
  }
  const failures = diagnostics.failures || [];
  const unavailable = diagnostics.data_unavailable || { count: 0, trial_ids: [] };
  const defaulted = Object.entries(diagnostics.defaulted_fields || {});
  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      {unavailable.count ? (
        <Alert
          type="warning"
          showIcon
          message={`数据不可用候选 ${unavailable.count} 个`}
          description={`候选：${(unavailable.trial_ids || []).map((id) => `#${id}`).join("、")}`}
        />
      ) : null}
      {failures.length ? (
        <Table
          rowKey="error_code"
          size="small"
          pagination={false}
          dataSource={failures}
          scroll={{ x: 480 }}
          columns={[
            {
              title: "失败原因",
              dataIndex: "error_code",
              width: 180,
              render: (value) => <Tag color="error">{value}</Tag>,
            },
            { title: "数量", dataIndex: "count", width: 70 },
            {
              title: "候选",
              dataIndex: "trial_ids",
              width: 160,
              render: (values) => (
                <Text style={{ fontSize: 12 }}>
                  {(values || []).map((id) => `#${id}`).join("、")}
                </Text>
              ),
            },
            {
              title: "样例",
              dataIndex: "samples",
              render: (values) => {
                const text = (values || [])[0];
                if (!text) return "-";
                return (
                  <Tooltip title={text}>
                    <Text ellipsis style={{ maxWidth: 260, display: "inline-block" }}>
                      {text}
                    </Text>
                  </Tooltip>
                );
              },
            },
          ]}
        />
      ) : (
        <Text type="secondary">无失败聚类</Text>
      )}
      {defaulted.length ? (
        <Space size={4} wrap>
          <Text type="secondary">默认字段：</Text>
          {defaulted.map(([field, count]) => (
            <Tag key={field} color="gold">
              {field} × {count}
            </Tag>
          ))}
        </Space>
      ) : null}
    </Space>
  );
}

const STARTABLE = new Set(["draft", "paused", "budget_exceeded", "converged"]);
const PAUSABLE = new Set(["running", "budget_exceeded"]);
const STOPPABLE = new Set(["running", "paused", "budget_exceeded", "converged"]);

export default function LabCampaignPage() {
  const { campaignId } = useParams();
  const navigate = useNavigate();
  const id = Number(campaignId);
  const [campaign, setCampaign] = useState(null);
  const [report, setReport] = useState(null);
  const [diagnostics, setDiagnostics] = useState(null);
  const [generationId, setGenerationId] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [acting, setActing] = useState(false);

  const load = useCallback(
    async (requestedGeneration) => {
      setLoading(true);
      setError(null);
      try {
        const [campaignData, reportData] = await Promise.all([
          labCampaign(id),
          labCampaignReport(id, requestedGeneration ? { generation_id: requestedGeneration } : undefined),
        ]);
        setCampaign(campaignData);
        setReport(reportData);
        const chosen = requestedGeneration ?? reportData?.generation?.generation_id ?? null;
        setGenerationId(chosen);
        if (chosen) {
          setDiagnostics(await labCampaignDiagnostics(id, { generation_id: chosen }));
        } else {
          setDiagnostics(null);
        }
      } catch (loadError) {
        setError(loadError);
      } finally {
        setLoading(false);
      }
    },
    [id]
  );

  useEffect(() => {
    load();
  }, [load]);

  const runAction = async (action, label) => {
    setActing(true);
    try {
      await action(id);
      message.success(`${label}成功`);
      await load(generationId);
    } catch (actionError) {
      message.error(errorText(actionError));
    } finally {
      setActing(false);
    }
  };

  const generation = report?.generation || null;
  const candidates = useMemo(() => report?.candidates || [], [report]);
  const status = campaign?.status || "draft";
  const statusInfo = campaignStatus(status);
  const totals = campaign?.trials_by_status || {};
  const trialsTotal = campaign?.trials_total || 0;
  const scored = Number(totals.scored || 0);
  const failed = Number(totals.failed || 0) + Number(totals.cancelled || 0);
  const budget = budgetItems(campaign?.budget, campaign?.usage);

  if (error?.status === 503) {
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

  if (loading && !campaign) {
    return <Spin style={{ display: "block", padding: 80, textAlign: "center" }} />;
  }

  if (error) {
    return (
      <div className="page-stack">
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/lab")}>
          返回研究项目
        </Button>
        <Alert
          type="error"
          showIcon
          message="项目加载失败"
          description={errorText(error)}
          action={<Button size="small" onClick={() => load(generationId)}>重试</Button>}
        />
      </div>
    );
  }

  const candidateColumns = [
    {
      title: "排名",
      dataIndex: "rank",
      width: 64,
      render: (value) => (value ? <Text strong>#{value}</Text> : "-"),
    },
    {
      title: "候选",
      dataIndex: "trial_id",
      width: 90,
      render: (value) => (
        <Typography.Link onClick={() => navigate(`/lab/trials/${value}`)}>
          #{value}
        </Typography.Link>
      ),
    },
    { title: "动作", dataIndex: "action_type", width: 130 },
    {
      title: "状态",
      dataIndex: "status",
      width: 90,
      render: (value) => {
        const info = trialStatus(value);
        return <Tag color={info.color}>{info.text}</Tag>;
      },
    },
    {
      title: "PSR",
      dataIndex: "psr",
      width: 100,
      render: (value, record) => <MetricValue value={value} indeterminate={record.indeterminate} />,
    },
    {
      title: "DSR",
      dataIndex: "dsr",
      width: 100,
      render: (value, record) => <MetricValue value={value} indeterminate={record.indeterminate} />,
    },
    {
      title: "样本",
      dataIndex: "sample_n",
      width: 70,
      render: (value) => value ?? "-",
    },
    {
      title: "覆盖率",
      dataIndex: "coverage",
      width: 84,
      render: (value) => pct(value, 1),
    },
    {
      title: "门禁",
      dataIndex: "verdict",
      width: 90,
      render: (value) => {
        const info = verdictInfo(value);
        return <Tag color={info.color}>{info.text}</Tag>;
      },
    },
    {
      title: "默认字段",
      dataIndex: "defaulted_fields",
      width: 200,
      render: (values) => {
        if (!values?.length) return <Text type="secondary">-</Text>;
        return (
          <Space size={2} wrap>
            {values.map((field) => (
              <Tag key={field} color="gold">
                {field}
              </Tag>
            ))}
          </Space>
        );
      },
    },
    {
      title: "指标",
      key: "metrics",
      width: 230,
      render: (_, record) => <Text style={{ fontSize: 12 }}>{metricSummary(record.metrics)}</Text>,
    },
    {
      title: "失败原因",
      dataIndex: "error_code",
      width: 170,
      render: (value, record) =>
        value ? (
          <Tooltip title={record.error_detail || value}>
            <Tag color="error">{value}</Tag>
          </Tooltip>
        ) : (
          "-"
        ),
    },
  ];

  return (
    <div className="page-stack">
      <Space wrap>
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/lab")}>
          返回研究项目
        </Button>
      </Space>

      <Space direction="vertical" size={2}>
        <Space wrap size={8}>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {campaign?.name}
          </Typography.Title>
          <Tag color={statusInfo.color}>{statusInfo.text}</Tag>
        </Space>
        <Space wrap size={8}>
          <Text type="secondary">目标：{campaign?.goal || "-"}</Text>
          <Text type="secondary">
            基线：{campaign?.base_strategy_name || "-"} v{campaign?.base_version ?? "-"}
          </Text>
          {campaign?.model ? <Text type="secondary">模型：{campaign.model}</Text> : null}
        </Space>
      </Space>

      <Row gutter={[16, 16]}>
        <Col xs={24} md={10} xl={9}>
          <Card title="运行状态" loading={loading && !campaign}>
            <Descriptions column={{ xs: 1, sm: 2, md: 1, xl: 2 }} size="small">
              <Descriptions.Item label="状态">
                <Tag color={statusInfo.color}>{statusInfo.text}</Tag>
              </Descriptions.Item>
              <Descriptions.Item label="当前代">
                {generation
                  ? `第 ${generation.generation_no} 代（${generation.status}）`
                  : "-"}
              </Descriptions.Item>
              <Descriptions.Item label="试验进度">
                <Space direction="vertical" size={2} style={{ width: "100%" }}>
                  <Progress
                    percent={trialsTotal ? Math.round((scored / trialsTotal) * 1000) / 10 : 0}
                    size="small"
                    format={() => `${scored}/${trialsTotal}`}
                  />
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    已评分 {scored} · 失败/取消 {failed} · 共 {trialsTotal}
                  </Text>
                </Space>
              </Descriptions.Item>
              <Descriptions.Item label="创建">
                {formatTime(campaign?.created_at)}
              </Descriptions.Item>
              <Descriptions.Item label="更新">
                {formatTime(campaign?.updated_at)}
              </Descriptions.Item>
              <Descriptions.Item label="预算用量">
                {budget.length ? (
                  <Space direction="vertical" size={4} style={{ width: "100%" }}>
                    {budget.map((item) => (
                      <div key={item.key}>
                        <div className="lab-budget-line">
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {item.label}
                          </Text>
                          <Text style={{ fontSize: 12 }}>
                            {item.used}/{item.limit}
                          </Text>
                        </div>
                        <Progress
                          percent={Math.min(100, Math.round(item.ratio * 1000) / 10)}
                          size="small"
                          format={(value) => `${value.toFixed(1)}%`}
                        />
                      </div>
                    ))}
                  </Space>
                ) : (
                  <Text type="secondary">未设预算</Text>
                )}
              </Descriptions.Item>
            </Descriptions>
            <Space wrap style={{ marginTop: 12 }}>
              <Popconfirm
                title="启动研究项目"
                description="将推进项目到运行中并开启新代（如无开放代次）。"
                okText="启动"
                cancelText="取消"
                onConfirm={() => runAction(labCampaignStart, "启动")}
                disabled={!STARTABLE.has(status) || acting}
              >
                <Button
                  type="primary"
                  size="small"
                  icon={<PlayCircleOutlined />}
                  disabled={!STARTABLE.has(status)}
                  loading={acting}
                >
                  启动
                </Button>
              </Popconfirm>
              <Popconfirm
                title="暂停研究项目"
                description="暂停后不再接受新动作，已提交候选继续执行。"
                okText="暂停"
                cancelText="取消"
                onConfirm={() => runAction(labCampaignPause, "暂停")}
                disabled={!PAUSABLE.has(status) || acting}
              >
                <Button
                  size="small"
                  icon={<PauseCircleOutlined />}
                  disabled={!PAUSABLE.has(status)}
                >
                  暂停
                </Button>
              </Popconfirm>
              <Popconfirm
                title="结束研究项目"
                description="将关闭开放代次并把项目置为待评审，确认结束？"
                okText="结束"
                cancelText="取消"
                onConfirm={() => runAction(labCampaignStop, "结束")}
                disabled={!STOPPABLE.has(status) || acting}
              >
                <Button
                  danger
                  size="small"
                  icon={<StopOutlined />}
                  disabled={!STOPPABLE.has(status)}
                >
                  停止
                </Button>
              </Popconfirm>
            </Space>
          </Card>
        </Col>
        <Col xs={24} md={14} xl={15}>
          {campaign?.protocol?.agent && <Iterations campaign={campaign} reload={load} />}
          <Card title="代级报告">
            <Space wrap style={{ marginBottom: 16 }}>
              <Select
                size="small"
                style={{ minWidth: 180 }}
                value={generationId ?? undefined}
                placeholder="选择代次"
                onChange={(value) => load(value)}
                options={(report?.generations || []).map((item) => ({
                  value: item.generation_id,
                  label: `第 ${item.generation_no} 代 · ${item.status}`,
                }))}
              />
              <Button
                size="small"
                icon={<DownloadOutlined />}
                disabled={!report}
                onClick={() => downloadJson(`campaign_${id}_report.json`, report)}
              >
                报告 JSON
              </Button>
              <Button
                size="small"
                icon={<DownloadOutlined />}
                disabled={!diagnostics}
                onClick={() => downloadJson(`campaign_${id}_diagnostics.json`, diagnostics)}
              >
                诊断 JSON
              </Button>
            </Space>
            {generation ? (
              <Space direction="vertical" size={16} style={{ width: "100%" }}>
                <GenerationStats generation={generation} />
                <div>
                  <Text strong>DSR 分布</Text>
                  <DsrDistribution candidates={candidates} />
                </div>
                <div>
                  <Text strong>失败原因聚类</Text>
                  <div style={{ marginTop: 8 }}>
                    <FailureClusters diagnostics={diagnostics} />
                  </div>
                </div>
              </Space>
            ) : (
              <Empty description="项目还没有代次，启动后会开启第 1 代" />
            )}
          </Card>
        </Col>
      </Row>

      <Card title={`候选（${candidates.length}）`}>
        <Table
          rowKey="trial_id"
          size="middle"
          loading={loading}
          dataSource={candidates}
          columns={candidateColumns}
          scroll={{ x: 1320 }}
          pagination={{ defaultPageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
          locale={{ emptyText: "本代还没有候选" }}
        />
      </Card>
    </div>
  );
}
