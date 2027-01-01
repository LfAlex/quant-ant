import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Col,
  Collapse,
  Descriptions,
  Empty,
  Form,
  Grid,
  Input,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import {
  ArrowLeftOutlined,
  CloudUploadOutlined,
  ReloadOutlined,
  RocketOutlined,
  RollbackOutlined,
} from "@ant-design/icons";
import OriginBadge from "../components/OriginBadge.jsx";
import RiskReport from "./RiskReport.jsx";
import ShadowReport from "./ShadowReport.jsx";
import {
  errorText,
  labCampaignReport,
  labCampaigns,
  labPublish,
  labPublishApproval,
  labPublishPreview,
  labPublishes,
  labRollback,
  labTrial,
} from "../api.js";
import {
  approvalMode,
  campaignStatus,
  formatDiffValue,
  formatTime,
  publishMode,
  shortHash,
  trialStatus,
} from "../labShared.js";

const { Text } = Typography;

const CHANGE_KIND = {
  added: { text: "新增", color: "green" },
  removed: { text: "移除", color: "red" },
  modified: { text: "修改", color: "blue" },
};

function changeKind(kind) {
  return CHANGE_KIND[kind] || { text: kind || "-", color: "default" };
}

function beforeText(item) {
  return item.change === "added" ? "（新增）" : formatDiffValue(item.before);
}

function afterText(item) {
  return item.change === "removed" ? "（移除）" : formatDiffValue(item.after);
}

export function PublishIssueList({ items, color = "red" }) {
  if (!items?.length) return null;
  return (
    <Space direction="vertical" size={6} style={{ width: "100%" }}>
      {items.map((item, index) => (
        <div key={`${item.code || "ISSUE"}-${index}`}>
          <Tag color={color}>{item.code || "ERROR"}</Tag>
          <Text>{item.message || "-"}</Text>
          {item.detail ? (
            <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
              {JSON.stringify(item.detail)}
            </Text>
          ) : null}
        </div>
      ))}
    </Space>
  );
}

export function PublishDiff({ changes }) {
  const screens = Grid.useBreakpoint();
  if (!changes?.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="线上配置与候选一致，无字段变更" />;
  }
  if (!screens.md) {
    return (
      <Collapse
        className="publish-diff"
        size="small"
        items={changes.map((item) => ({
          key: item.path,
          label: (
            <Space wrap size={6}>
              <Text code>{item.path}</Text>
              <Tag color={changeKind(item.change).color}>{changeKind(item.change).text}</Tag>
            </Space>
          ),
          children: (
            <Descriptions size="small" column={1} bordered>
              <Descriptions.Item label="旧值">{beforeText(item)}</Descriptions.Item>
              <Descriptions.Item label="新值">{afterText(item)}</Descriptions.Item>
            </Descriptions>
          ),
        }))}
      />
    );
  }
  return (
    <Table
      rowKey="path"
      size="small"
      dataSource={changes}
      pagination={false}
      scroll={{ x: 720 }}
      columns={[
        {
          title: "配置路径",
          dataIndex: "path",
          width: 220,
          render: (value) => <Text code>{value}</Text>,
        },
        {
          title: "变更",
          dataIndex: "change",
          width: 90,
          render: (value) => (
            <Tag color={changeKind(value).color}>{changeKind(value).text}</Tag>
          ),
        },
        {
          title: "旧值",
          dataIndex: "before",
          render: (_, record) => <Text>{beforeText(record)}</Text>,
        },
        {
          title: "新值",
          dataIndex: "after",
          render: (_, record) => <Text>{afterText(record)}</Text>,
        },
      ]}
    />
  );
}

function HashText({ value }) {
  if (!value) return <Text type="secondary">-</Text>;
  return (
    <Tooltip title={value}>
      <Text code>{shortHash(value)}</Text>
    </Tooltip>
  );
}

export default function LabPublishPage() {
  const navigate = useNavigate();
  const [campaigns, setCampaigns] = useState([]);
  const [campaignsLoading, setCampaignsLoading] = useState(true);
  const [campaignError, setCampaignError] = useState(null);
  const [campaignId, setCampaignId] = useState(null);
  const [report, setReport] = useState(null);
  const [reportLoading, setReportLoading] = useState(false);
  const [reportError, setReportError] = useState(null);
  const [trialId, setTrialId] = useState(null);
  const [trial, setTrial] = useState(null);
  const [trialLoading, setTrialLoading] = useState(false);
  const [mode, setMode] = useState("normal");
  const [preview, setPreview] = useState(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [approval, setApproval] = useState(null);
  const [approvalOpen, setApprovalOpen] = useState(false);
  const [approvalLoading, setApprovalLoading] = useState(false);
  const [publishing, setPublishing] = useState(false);
  const [actionResult, setActionResult] = useState(null);
  const [records, setRecords] = useState([]);
  const [recordsLoading, setRecordsLoading] = useState(true);
  const [recordsError, setRecordsError] = useState(null);
  const [rollbackTarget, setRollbackTarget] = useState(null);
  const [rollbackLoading, setRollbackLoading] = useState(false);
  const [approvalForm] = Form.useForm();
  const [rollbackForm] = Form.useForm();

  const loadCampaigns = useCallback(async () => {
    setCampaignsLoading(true);
    setCampaignError(null);
    try {
      const data = await labCampaigns({ limit: 200 });
      setCampaigns(data?.items || []);
    } catch (error) {
      setCampaignError(error);
      if (error?.status !== 503) message.error(errorText(error));
    } finally {
      setCampaignsLoading(false);
    }
  }, []);

  const loadRecords = useCallback(async () => {
    setRecordsLoading(true);
    setRecordsError(null);
    try {
      const data = await labPublishes({ limit: 200 });
      setRecords(data?.items || []);
    } catch (error) {
      setRecordsError(error);
      if (error?.status !== 503) message.error(errorText(error));
    } finally {
      setRecordsLoading(false);
    }
  }, []);

  useEffect(() => {
    loadCampaigns();
    loadRecords();
  }, [loadCampaigns, loadRecords]);

  const resetPreview = useCallback(() => {
    setPreview(null);
    setApproval(null);
    setActionResult(null);
  }, []);

  const handleCampaignChange = async (value) => {
    setCampaignId(value);
    setReport(null);
    setReportError(null);
    setTrialId(null);
    setTrial(null);
    resetPreview();
    if (value === null || value === undefined) return;
    setReportLoading(true);
    try {
      setReport(await labCampaignReport(value));
    } catch (error) {
      setReportError(error);
      message.error(errorText(error));
    } finally {
      setReportLoading(false);
    }
  };

  const handleTrialChange = async (value) => {
    setTrialId(value);
    setTrial(null);
    resetPreview();
    if (value === null || value === undefined) return;
    setTrialLoading(true);
    try {
      setTrial(await labTrial(value));
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setTrialLoading(false);
    }
  };

  const runPreview = async () => {
    if (!trialId || !trial?.snapshot_id) return;
    setPreviewLoading(true);
    setActionResult(null);
    try {
      const data = await labPublishPreview({
        snapshot_id: trial.snapshot_id,
        trial_id: trialId,
        mode,
      });
      setPreview(data);
      setApproval(null);
    } catch (error) {
      setPreview(null);
      setApproval(null);
      message.error(errorText(error));
    } finally {
      setPreviewLoading(false);
    }
  };

  const handleModeChange = (value) => {
    setMode(value);
    resetPreview();
  };

  const openApproval = () => {
    approvalForm.resetFields();
    setApprovalOpen(true);
  };

  const submitApproval = async () => {
    let values;
    try {
      values = await approvalForm.validateFields();
    } catch {
      return;
    }
    setApprovalLoading(true);
    try {
      const created = await labPublishApproval({
        snapshot_id: trial.snapshot_id,
        trial_id: trialId,
        approval_note: values.approval_note,
        confirm: values.confirm,
      });
      setApproval(created);
      setApprovalOpen(false);
      message.success("审批单已生成");
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setApprovalLoading(false);
    }
  };

  const canPublish = Boolean(preview && !preview.blocking?.length && approval);
  const publishHint = !preview
    ? "请先试发布"
    : preview.blocking?.length
      ? "存在阻断项，禁止发布"
      : !approval
        ? "请先生成审批单"
        : null;

  const executePublish = async () => {
    if (!canPublish) return;
    setPublishing(true);
    try {
      const result = await labPublish({
        snapshot_id: trial.snapshot_id,
        trial_id: trialId,
        approval_id: approval.approval_id,
        mode,
      });
      setActionResult({ type: "publish", data: result });
      setPreview(null);
      setApproval(null);
      await loadRecords();
      message.success(`已发布 ${result.name} v${result.version}`);
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setPublishing(false);
    }
  };

  const openRollback = (record) => {
    setRollbackTarget(record);
    rollbackForm.resetFields();
  };

  const executeRollback = async () => {
    let values;
    try {
      values = await rollbackForm.validateFields();
    } catch {
      return;
    }
    setRollbackLoading(true);
    try {
      const result = await labRollback({
        name: rollbackTarget.strategy_name,
        to_version: rollbackTarget.from_version,
        reason: values.reason,
        confirm: values.confirm,
      });
      setRollbackTarget(null);
      resetPreview();
      setActionResult({ type: "rollback", data: result });
      await loadRecords();
      message.success(`已回滚，生成 v${result.version}`);
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setRollbackLoading(false);
    }
  };

  const candidateOptions = useMemo(
    () => (report?.candidates || []).map((item) => ({
      value: item.trial_id,
      label: `#${item.trial_id} · ${item.action_type} · ${trialStatus(item.status).text}`,
    })),
    [report]
  );

  const recordColumns = [
    {
      title: "策略",
      dataIndex: "strategy_name",
      width: 190,
      fixed: "left",
      render: (value, record) => (
        <Space size={4} wrap>
          <Text strong>{value}</Text>
          <OriginBadge item={record} />
        </Space>
      ),
    },
    {
      title: "版本关系",
      key: "version",
      width: 130,
      render: (_, record) => (
        <Space size={4} wrap>
          <Tag>v{record.from_version ?? "-"}</Tag>
          <Text type="secondary">→</Text>
          <Tag color="blue">v{record.to_version}</Tag>
        </Space>
      ),
    },
    {
      title: "模式",
      dataIndex: "mode",
      width: 90,
      render: (value) => {
        const info = publishMode(value);
        return <Tag color={info.color}>{info.text}</Tag>;
      },
    },
    {
      title: "配置 hash（前 → 后）",
      key: "hash",
      width: 220,
      render: (_, record) => (
        <Space size={4} wrap>
          <HashText value={record.from_config_hash} />
          <Text type="secondary">→</Text>
          <HashText value={record.to_config_hash} />
        </Space>
      ),
    },
    {
      title: "审批",
      dataIndex: "approval_by",
      width: 190,
      render: (value, record) => {
        const info = approvalMode(record.approval_mode);
        return (
          <Space direction="vertical" size={2}>
            <Space size={4} wrap>
              <Text>{value || "-"}</Text>
              <Tag color={info.color}>{info.text}</Tag>
            </Space>
            {record.approval_note ? (
              <Tooltip title={record.approval_note}>
                <Text type="secondary" ellipsis style={{ maxWidth: 170, fontSize: 12 }}>
                  {record.approval_note}
                </Text>
              </Tooltip>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: "发布人",
      dataIndex: "published_by",
      width: 140,
      render: (value) => (
        <Tooltip title={value || ""}>
          <Text ellipsis style={{ maxWidth: 120 }}>{value || "-"}</Text>
        </Tooltip>
      ),
    },
    {
      title: "生效日",
      dataIndex: "effective_from",
      width: 120,
      render: (value) => <Text>{value || "-"}</Text>,
    },
    {
      title: "发布时间",
      dataIndex: "published_at",
      width: 170,
      render: (value) => <Text>{formatTime(value)}</Text>,
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 100,
      render: (value) => <Tag>{value || "-"}</Tag>,
    },
    {
      title: "操作",
      key: "action",
      width: 170,
      fixed: "right",
      render: (_, record) => (
        <Tooltip title={record.from_version ? "" : "没有可回滚的版本"}>
          <span>
            <Button
              size="small"
              danger
              icon={<RollbackOutlined />}
              disabled={record.from_version === null || record.from_version === undefined}
              onClick={() => openRollback(record)}
            >
              回滚到 v{record.from_version ?? "-"}
            </Button>
          </span>
        </Tooltip>
      ),
    },
  ];

  if (campaignError?.status === 503) {
    return (
      <div className="page-stack">
        <Alert
          type="warning"
          showIcon
          message="AI 研究未开启"
          description="服务端总开关 QUANT_RESEARCH_AI_ENABLED 未开启，发布中心暂不可用。"
        />
      </div>
    );
  }

  return (
    <div className="page-stack">
      <Space wrap>
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/lab")}>
          返回 AI 研究
        </Button>
        <Text strong style={{ fontSize: 18 }}>发布中心</Text>
      </Space>

      {campaignError ? (
        <Alert
          type="error"
          showIcon
          message="研究项目加载失败"
          description={errorText(campaignError)}
          action={<Button size="small" onClick={loadCampaigns}>重试</Button>}
        />
      ) : null}

      {actionResult ? (
        <Alert
          type={actionResult.type === "publish" ? "success" : "warning"}
          showIcon
          closable
          onClose={() => setActionResult(null)}
          message={
            actionResult.type === "publish"
              ? `已发布 ${actionResult.data.name} v${actionResult.data.version}`
              : `已回滚，生成 v${actionResult.data.version}`
          }
          description={[
            `模式：${publishMode(actionResult.data.mode).text}`,
            `审批：${approvalMode(actionResult.data.approval_mode).text}`,
            actionResult.data.previous_version != null
              ? `上一版本：v${actionResult.data.previous_version}`
              : null,
            `生效日：${actionResult.data.effective_from || "-"}`,
          ].filter(Boolean).join(" · ")}
        />
      ) : null}

      <Card title="选择发布目标" extra={(
        <Button icon={<ReloadOutlined />} onClick={loadCampaigns} loading={campaignsLoading}>
          刷新
        </Button>
      )}>
        <Row gutter={[12, 12]}>
          <Col xs={24} md={10}>
            <Space direction="vertical" size={4} style={{ width: "100%" }}>
              <Text type="secondary">研究项目</Text>
              <Select
                aria-label="研究项目"
                style={{ width: "100%" }}
                placeholder="选择研究项目"
                loading={campaignsLoading}
                value={campaignId ?? undefined}
                onChange={handleCampaignChange}
                options={campaigns.map((item) => ({
                  value: item.campaign_id,
                  label: `${item.name}（${campaignStatus(item.status).text}）`,
                }))}
              />
            </Space>
          </Col>
          <Col xs={24} md={10}>
            <Space direction="vertical" size={4} style={{ width: "100%" }}>
              <Text type="secondary">候选</Text>
              <Select
                aria-label="候选"
                style={{ width: "100%" }}
                placeholder={campaignId ? "选择候选" : "先选择研究项目"}
                disabled={!campaignId}
                loading={reportLoading || trialLoading}
                value={trialId ?? undefined}
                onChange={handleTrialChange}
                options={candidateOptions}
              />
            </Space>
          </Col>
          <Col xs={24} md={4}>
            <Space direction="vertical" size={4} style={{ width: "100%" }}>
              <Text type="secondary">模式</Text>
              <Select
                aria-label="发布模式"
                style={{ width: "100%" }}
                value={mode}
                onChange={handleModeChange}
                options={[
                  { value: "normal", label: "普通" },
                  { value: "rebase", label: "重基" },
                ]}
              />
            </Space>
          </Col>
        </Row>
        <Space wrap style={{ marginTop: 12 }}>
          <Button
            type="primary"
            icon={<CloudUploadOutlined />}
            loading={previewLoading}
            disabled={!trial?.snapshot_id}
            onClick={runPreview}
          >
            试发布
          </Button>
          {trial ? (
            <Text type="secondary">
              快照 #{trial.snapshot_id} · {trialStatus(trial.status).text}
            </Text>
          ) : null}
        </Space>
        {!campaignsLoading && !campaigns.length ? (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description="还没有研究项目，先创建项目并完成候选评分"
            style={{ marginTop: 16 }}
          >
            <Button onClick={() => navigate("/lab")}>去 AI 研究</Button>
          </Empty>
        ) : null}
        {reportError ? (
          <Alert
            type="error"
            showIcon
            style={{ marginTop: 12 }}
            message="候选加载失败"
            description={errorText(reportError)}
          />
        ) : null}
      </Card>

      <Card title="试发布预览">
        {!preview ? (
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description="选择候选后点击“试发布”，预览 diff、阻断项与警告"
          />
        ) : (
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Descriptions size="small" column={{ xs: 1, md: 2 }}>
              <Descriptions.Item label="策略">{preview.strategy_name}</Descriptions.Item>
              <Descriptions.Item label="模式">
                <Tag color={publishMode(preview.mode).color}>{publishMode(preview.mode).text}</Tag>
                {preview.rebased ? <Tag color="orange">已重基</Tag> : null}
                {preview.replayed ? <Tag color="green">幂等重放</Tag> : null}
              </Descriptions.Item>
              <Descriptions.Item label="当前线上版本">v{preview.active_version}</Descriptions.Item>
              <Descriptions.Item label="候选试验">#{preview.trial_id ?? "-"}</Descriptions.Item>
              <Descriptions.Item label="快照 hash">
                <HashText value={preview.snapshot_config_hash} />
              </Descriptions.Item>
              <Descriptions.Item label="候选 hash">
                <HashText value={preview.candidate_config_hash} />
              </Descriptions.Item>
              <Descriptions.Item label="最终 hash">
                <HashText value={preview.final_config_hash} />
              </Descriptions.Item>
              <Descriptions.Item label="配置变更">{preview.diff?.length || 0} 处</Descriptions.Item>
            </Descriptions>

            {preview.blocking?.length ? (
              <Alert
                type="error"
                showIcon
                message={`阻断项（${preview.blocking.length}）`}
                description={<PublishIssueList items={preview.blocking} />}
              />
            ) : null}
            {preview.warnings?.length ? (
              <Alert
                type="warning"
                showIcon
                message={`警告（${preview.warnings.length}）`}
                description={<PublishIssueList items={preview.warnings} color="orange" />}
              />
            ) : null}

            <div>
              <Text strong>配置 diff</Text>
              <div style={{ marginTop: 8 }}>
                <PublishDiff changes={preview.diff || []} />
              </div>
            </div>

            <Space direction="vertical" size={12} style={{ width: "100%" }}>
              <Space wrap>
                <Button
                  icon={<CloudUploadOutlined />}
                  disabled={Boolean(preview.blocking?.length)}
                  onClick={openApproval}
                >
                  {approval ? "重新生成审批单" : "生成审批单"}
                </Button>
                <Tooltip title={publishHint || ""}>
                  <span>
                    <Popconfirm
                      title="确认执行发布？"
                      description={`${preview.strategy_name} 将发布为 v${preview.active_version + 1}，审批模式 ${approvalMode(approval?.approval_mode).text}。`}
                      okText="发布"
                      cancelText="取消"
                      disabled={!canPublish}
                      onConfirm={executePublish}
                    >
                      <Button
                        type="primary"
                        danger
                        icon={<RocketOutlined />}
                        loading={publishing}
                        disabled={!canPublish}
                      >
                        执行发布
                      </Button>
                    </Popconfirm>
                  </span>
                </Tooltip>
              </Space>
              {approval ? (
                <Alert
                  type="info"
                  showIcon
                  message={(
                    <Space wrap size={6}>
                      <Text>审批单 #{approval.approval_id}</Text>
                      <Tag color={approvalMode(approval.approval_mode).color}>
                        {approvalMode(approval.approval_mode).text}
                      </Tag>
                      <Text type="secondary">审批人：{approval.approval_by}</Text>
                    </Space>
                  )}
                  description={`理由：${approval.approval_note}`}
                />
              ) : null}
            </Space>
          </Space>
        )}
      </Card>

      <Card
        title={`发布记录（${records.length}）`}
        extra={(
          <Button icon={<ReloadOutlined />} onClick={loadRecords} loading={recordsLoading}>
            刷新
          </Button>
        )}
      >
        {recordsError ? (
          <Alert
            type="error"
            showIcon
            message="发布记录加载失败"
            description={errorText(recordsError)}
            style={{ marginBottom: 12 }}
          />
        ) : null}
        <Table
          rowKey="publish_id"
          size="middle"
          loading={recordsLoading}
          dataSource={records}
          columns={recordColumns}
          scroll={{ x: 1500 }}
          pagination={{ defaultPageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
          locale={{ emptyText: "还没有发布记录" }}
        />
      </Card>

      <Collapse items={[{ key: "shadow", label: "影子对比", children: <ShadowReport /> },
        { key: "risk", label: "风险归因", children: <RiskReport /> }]} />
      <Modal
        title="生成审批单"
        open={approvalOpen}
        onCancel={() => setApprovalOpen(false)}
        onOk={submitApproval}
        okText="生成审批单"
        cancelText="取消"
        confirmLoading={approvalLoading}
        destroyOnHidden
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message="单人环境审批"
          description="当前没有独立审批人，将记录为“降级单人”；请填写理由并勾选确认。"
        />
        <Form form={approvalForm} layout="vertical">
          <Form.Item
            name="approval_note"
            label="审批说明"
            rules={[{ required: true, message: "请填写审批说明" }]}
          >
            <Input.TextArea
              rows={3}
              maxLength={4000}
              placeholder="说明发布依据、主要风险与回滚预案"
            />
          </Form.Item>
          <Form.Item
            name="confirm"
            valuePropName="checked"
            rules={[{
              validator: (_, value) => (
                value ? Promise.resolve() : Promise.reject(new Error("请勾选确认"))
              ),
            }]}
          >
            <Checkbox>我确认以本人身份审批本次发布（降级单人模式）</Checkbox>
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title="回滚策略版本"
        open={Boolean(rollbackTarget)}
        onCancel={() => setRollbackTarget(null)}
        onOk={executeRollback}
        okText="确认回滚"
        okButtonProps={{ danger: true }}
        cancelText="取消"
        confirmLoading={rollbackLoading}
        destroyOnHidden
      >
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message={`将 ${rollbackTarget?.strategy_name || ""} 回滚到 v${rollbackTarget?.from_version ?? "-"}`}
          description="回滚会生成新版本，不删除历史；需要填写理由并二次确认。"
        />
        <Form form={rollbackForm} layout="vertical">
          <Form.Item
            name="reason"
            label="回滚理由"
            rules={[{ required: true, message: "请填写回滚理由" }]}
          >
            <Input.TextArea rows={3} maxLength={4000} placeholder="说明回滚原因与影响范围" />
          </Form.Item>
          <Form.Item
            name="confirm"
            valuePropName="checked"
            rules={[{
              validator: (_, value) => (
                value ? Promise.resolve() : Promise.reject(new Error("请勾选确认"))
              ),
            }]}
          >
            <Checkbox>我确认执行回滚（本人审批，降级单人模式）</Checkbox>
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
