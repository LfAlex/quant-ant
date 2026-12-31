import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  Row,
  Space,
  Spin,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { ArrowLeftOutlined, DownloadOutlined } from "@ant-design/icons";
import EChart from "../components/EChart.jsx";
import {
  api,
  downloadJson,
  errorText,
  labArtifactPath,
  labCampaign,
  labCampaignReport,
  labTrial,
  labTrialDiagnostics,
} from "../api.js";
import {
  candidateByTrial,
  configDiff,
  formatDiffValue,
  formatTime,
  isDataUnavailable,
  metricSummary,
  num,
  pct,
  trialStatus,
  verdictInfo,
} from "../labShared.js";
import { FailureClusters, MetricValue } from "./LabCampaignPage.jsx";

const { Text, Paragraph } = Typography;

function shortHash(value) {
  if (!value) return "-";
  return String(value).length > 12 ? `${String(value).slice(0, 12)}…` : String(value);
}

function lineOption(points, { name, percent = false } = {}) {
  const dates = (points || []).map((item) => item.date);
  const values = (points || []).map((item) => Number(item.value));
  return {
    tooltip: {
      trigger: "axis",
      valueFormatter: (value) => (percent ? pct(value) : num(value, 4)),
    },
    grid: { left: 56, right: 18, top: 24, bottom: 40 },
    xAxis: { type: "category", data: dates, boundaryGap: false },
    yAxis: {
      type: "value",
      name,
      scale: true,
      axisLabel: { formatter: (value) => (percent ? `${(value * 100).toFixed(1)}%` : value) },
    },
    series: [
      {
        name,
        type: "line",
        showSymbol: false,
        data: values,
        areaStyle: { opacity: 0.12 },
        lineStyle: { width: 2 },
      },
    ],
  };
}

function DiffValue({ value }) {
  const text = formatDiffValue(value);
  return (
    <Tooltip title={text}>
      <Text code style={{ fontSize: 12, maxWidth: 260, display: "inline-block", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", verticalAlign: "bottom" }}>
        {text}
      </Text>
    </Tooltip>
  );
}

export default function LabTrialPage() {
  const { trialId } = useParams();
  const navigate = useNavigate();
  const id = Number(trialId);
  const [state, setState] = useState({
    loading: true,
    error: null,
    trial: null,
    campaign: null,
    diagnostics: null,
    report: null,
    baselineConfig: null,
    baselineError: null,
    artifact: null,
    artifactError: null,
    artifactRow: null,
  });

  const load = useCallback(async () => {
    setState((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const trial = await labTrial(id);
      const [campaign, diagnostics] = await Promise.all([
        labCampaign(trial.campaign_id),
        labTrialDiagnostics(id),
      ]);
      let report = null;
      try {
        report = await labCampaignReport(trial.campaign_id, {
          generation_id: trial.generation_id,
        });
      } catch {
        report = null;
      }
      let baselineConfig = null;
      let baselineError = null;
      if (campaign?.base_strategy_id) {
        try {
          const detail = await api.get(`/api/strategies/${campaign.base_strategy_id}`);
          baselineConfig = detail?.config || null;
        } catch (fetchError) {
          baselineError = fetchError;
        }
      }
      const artifacts = trial.artifacts || [];
      const artifactRow =
        artifacts.find((item) => item.kind === "trial_result") || artifacts[0] || null;
      let artifact = null;
      let artifactError = null;
      if (artifactRow) {
        try {
          artifact = await api.get(labArtifactPath(id, artifactRow.artifact_id));
        } catch (fetchError) {
          artifactError = fetchError;
        }
      }
      setState({
        loading: false,
        error: null,
        trial,
        campaign,
        diagnostics,
        report,
        baselineConfig,
        baselineError,
        artifact,
        artifactError,
        artifactRow,
      });
    } catch (loadError) {
      setState((prev) => ({ ...prev, loading: false, error: loadError }));
    }
  }, [id]);

  useEffect(() => {
    load();
  }, [load]);

  const trial = state.trial;
  const candidate = useMemo(
    () => candidateByTrial(state.report?.candidates, id),
    [state.report, id]
  );
  const generation = useMemo(
    () =>
      (state.report?.generations || []).find(
        (item) => Number(item.generation_id) === Number(trial?.generation_id)
      ) || null,
    [state.report, trial]
  );
  const latestMetric = useMemo(() => {
    const metrics = trial?.metrics || [];
    return metrics.length ? metrics[metrics.length - 1] : null;
  }, [trial]);
  const metrics = latestMetric?.metrics || state.artifact?.metrics || {};
  const changes = useMemo(
    () => configDiff(state.baselineConfig || {}, trial?.resolved_config || {}),
    [state.baselineConfig, trial]
  );
  const navPoints = useMemo(() => state.artifact?.nav || [], [state.artifact]);
  const returnPoints = useMemo(() => state.artifact?.daily_returns || [], [state.artifact]);
  const statusInfo = trialStatus(trial?.status);
  const verdict = verdictInfo(latestMetric?.verdict || candidate?.verdict);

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

  if (state.loading && !trial) {
    return <Spin style={{ display: "block", padding: 80, textAlign: "center" }} />;
  }

  if (state.error) {
    return (
      <div className="page-stack">
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/lab")}>
          返回研究项目
        </Button>
        <Alert
          type="error"
          showIcon
          message="候选加载失败"
          description={errorText(state.error)}
          action={<Button size="small" onClick={load}>重试</Button>}
        />
      </div>
    );
  }

  const artifactPath = state.artifactRow
    ? labArtifactPath(id, state.artifactRow.artifact_id)
    : null;

  return (
    <div className="page-stack">
      <Space wrap>
        <Button icon={<ArrowLeftOutlined />} onClick={() => navigate("/lab")}>
          返回研究项目
        </Button>
        <Button
          onClick={() => navigate(`/lab/campaigns/${trial.campaign_id}`)}
        >
          返回项目：{state.campaign?.name || `#${trial.campaign_id}`}
        </Button>
      </Space>

      <Space direction="vertical" size={2}>
        <Space wrap size={8}>
          <Typography.Title level={4} style={{ margin: 0 }}>
            候选 #{trial.trial_id}
          </Typography.Title>
          <Tag color={statusInfo.color}>{statusInfo.text}</Tag>
          <Tag>{trial.action_type}</Tag>
          {candidate?.rank ? <Tag color="blue">排名 #{candidate.rank}</Tag> : null}
          <Tag color={verdict.color}>门禁：{verdict.text}</Tag>
        </Space>
        <Space wrap size={8}>
          <Text type="secondary">
            项目：{state.campaign?.name || "-"} · 第{" "}
            {generation?.generation_no ?? trial.generation_id} 代
          </Text>
          <Text type="secondary">创建：{formatTime(trial.created_at)}</Text>
          <Text type="secondary">完成：{formatTime(trial.finished_at)}</Text>
        </Space>
      </Space>

      {isDataUnavailable(trial.error_code) ? (
        <Alert
          type="warning"
          showIcon
          message="数据不可用，候选未完成回测"
          description={trial.error_detail || "数据不足（DATA_INSUFFICIENT），请检查行情覆盖与因子覆盖率。"}
        />
      ) : trial.error_code ? (
        <Alert
          type="error"
          showIcon
          message={`候选失败：${trial.error_code}`}
          description={trial.error_detail || "无更多错误信息"}
        />
      ) : null}

      {trial.defaulted_fields?.length ? (
        <Alert
          type="info"
          showIcon
          message="以下字段使用了默认值"
          description={(
            <Space size={4} wrap>
              {trial.defaulted_fields.map((field) => (
                <Tag key={field} color="gold">
                  {field}
                </Tag>
              ))}
            </Space>
          )}
        />
      ) : null}

      <Card>
        <Descriptions column={{ xs: 1, sm: 2, lg: 3 }} size="small">
          <Descriptions.Item label="动作">{trial.action_type}</Descriptions.Item>
          <Descriptions.Item label="窗口">{latestMetric?.window_name || "-"}</Descriptions.Item>
          <Descriptions.Item label="指标">{metricSummary(metrics)}</Descriptions.Item>
          <Descriptions.Item label="PSR">
            <MetricValue value={latestMetric?.psr} indeterminate={latestMetric?.psr == null} />
          </Descriptions.Item>
          <Descriptions.Item label="DSR">
            <MetricValue
              value={candidate?.dsr ?? latestMetric?.dsr}
              indeterminate={candidate?.indeterminate ?? latestMetric?.dsr == null}
            />
          </Descriptions.Item>
          <Descriptions.Item label="N_eff / N_trial">
            {generation ? (
              <Space size={4}>
                <MetricValue value={generation.n_eff} indeterminate={generation.n_eff_indeterminate} />
                <Text type="secondary">/ {generation.n_trial}</Text>
              </Space>
            ) : (
              "-"
            )}
          </Descriptions.Item>
          <Descriptions.Item label="样本">{latestMetric?.sample_n ?? "-"}</Descriptions.Item>
          <Descriptions.Item label="覆盖率">{pct(latestMetric?.coverage, 1)}</Descriptions.Item>
          <Descriptions.Item label="spec hash">
            <Tooltip title={trial.spec_hash}>
              <Text code>{shortHash(trial.spec_hash)}</Text>
            </Tooltip>
          </Descriptions.Item>
          <Descriptions.Item label="resolved hash">
            <Tooltip title={trial.resolved_config_hash}>
              <Text code>{shortHash(trial.resolved_config_hash)}</Text>
            </Tooltip>
          </Descriptions.Item>
          <Descriptions.Item label="配置版本">{trial.config_schema_version}</Descriptions.Item>
        </Descriptions>
        <Space wrap style={{ marginTop: 12 }}>
          <Button
            size="small"
            icon={<DownloadOutlined />}
            onClick={() => downloadJson(`trial_${id}_diagnostics.json`, state.diagnostics)}
            disabled={!state.diagnostics}
          >
            诊断 JSON
          </Button>
          <Button
            size="small"
            icon={<DownloadOutlined />}
            type={artifactPath ? "default" : "dashed"}
            href={artifactPath || undefined}
            disabled={!artifactPath}
          >
            产物下载
          </Button>
          <Button
            size="small"
            icon={<DownloadOutlined />}
            onClick={() => downloadJson(`trial_${id}_config.json`, trial.resolved_config)}
          >
            配置 JSON
          </Button>
        </Space>
      </Card>

      <Row gutter={[16, 16]}>
        <Col xs={24} md={12}>
          <Card title="净值曲线">
            {navPoints.length ? (
              <EChart option={lineOption(navPoints, { name: "净值" })} height={260} />
            ) : (
              <Empty
                description={
                  state.artifactRow
                    ? `产物不可用：${state.artifactError ? errorText(state.artifactError) : "内容为空"}`
                    : "该候选没有净值产物（回测未完成或失败）"
                }
              />
            )}
          </Card>
        </Col>
        <Col xs={24} md={12}>
          <Card title="日收益曲线">
            {returnPoints.length ? (
              <EChart
                option={lineOption(returnPoints, { name: "日收益", percent: true })}
                height={260}
              />
            ) : (
              <Empty
                description={
                  state.artifactRow ? "产物中没有日收益序列" : "该候选没有日收益产物"
                }
              />
            )}
          </Card>
        </Col>
      </Row>

      <Card title="相对基线差异">
        {metrics.benchmark_return === undefined && metrics.active_return === undefined ? (
          <Text type="secondary">该候选没有基准收益/超额收益指标，无法计算相对基线差异。</Text>
        ) : (
          <Row gutter={[12, 12]}>
            <Col xs={12} md={8}>
              <Statistic title="基准收益" value={pct(metrics.benchmark_return, 2)} />
            </Col>
            <Col xs={12} md={8}>
              <Statistic title="超额收益" value={pct(metrics.active_return, 2)} />
            </Col>
            <Col xs={24} md={8}>
              <Statistic title="相对基线配置变更" value={`${changes.length} 处`} />
            </Col>
          </Row>
        )}
      </Card>

      <Card title={`配置 diff（相对基线，${changes.length} 处变更）`}>
        {!state.baselineConfig ? (
          <Alert
            type="warning"
            showIcon
            message="基线配置不可用"
            description={
              state.baselineError
                ? errorText(state.baselineError)
                : "项目没有基线策略，无法对比配置。"
            }
          />
        ) : changes.length ? (
          <Table
            rowKey="path"
            size="small"
            pagination={{ defaultPageSize: 20, showSizeChanger: false, hideOnSinglePage: true }}
            dataSource={changes}
            scroll={{ x: 720 }}
            columns={[
              {
                title: "配置路径",
                dataIndex: "path",
                width: 240,
                render: (value) => <Text code>{value}</Text>,
              },
              {
                title: "基线",
                dataIndex: "before",
                render: (value) => <DiffValue value={value} />,
              },
              {
                title: "候选",
                dataIndex: "after",
                render: (value) => <DiffValue value={value} />,
              },
            ]}
          />
        ) : (
          <Text type="secondary">与基线配置一致，没有变更。</Text>
        )}
      </Card>

      <Card title="诊断">
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Paragraph type="secondary" style={{ margin: 0 }}>
            诊断包含代级失败聚类、默认字段与数据不可用候选；可下载完整 JSON 留档。
          </Paragraph>
          <FailureClusters diagnostics={state.diagnostics?.campaign_diagnostics} />
        </Space>
      </Card>
    </div>
  );
}
