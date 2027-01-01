import { useState } from "react";
import { Alert, Button, Card, Collapse, Form, Input, InputNumber, Popconfirm, Progress, Select, Space, Tag, Typography } from "antd";
import { api, errorText } from "../api.js";

export function canCommit(batch) {
  return Boolean(batch?.status === "ready" && batch.approval_by && batch.n_ok > 0 &&
    (batch.mode === "partial" || batch.n_ok === batch.n_target));
}

export default function FactorOperations({ backfill = false }) {
  const [batch, setBatch] = useState(null);
  const [report, setReport] = useState(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [form] = Form.useForm();
  const [batchId, setBatchId] = useState(null);

  const run = async (fn) => {
    setError("");
    setBusy(true);
    try {
      await fn();
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  };
  const action = (operation) => run(async () => {
    setBatch(await api.post(`/api/lab/rollouts/${batch.rollout_id}/${operation}`, { note, confirm: true }));
  });
  const refresh = async (operation, jobId) => {
    const values = await form.validateFields();
    const { factor, ...params } = values;
    const url = `/api/lab/factors/${encodeURIComponent(factor)}/backfill`;
    if (operation === "start") await api.post(url, params);
    if (jobId) await api.post(`${url}/${jobId}/${operation}`, {});
    setReport(await api.get(url, params));
  };
  const coverage = report?.coverage;
  return (
    <Space direction="vertical" style={{ width: "100%", minWidth: 0, overflowWrap: "anywhere" }}>
      <Card title={backfill ? "因子回填" : "因子版本升级"}>
        <Form form={form} layout="vertical" disabled={busy}
          initialValues={backfill ? { version: 1 } : { source: 1, target: 2, mode: "partial" }}
          onValuesChange={() => { setBatch(null); setReport(null); setNote(""); }}
          onFinish={(values) => run(async () => {
            if (backfill) return refresh();
            setBatch(await api.post("/api/lab/rollouts/preview", values));
          })}>
          <Space wrap align="start">
            <Form.Item name="factor" label="因子名" rules={[{ required: true, whitespace: true }]}>
              <Input placeholder="momentum_20" />
            </Form.Item>
            {(backfill ? [["version", "版本"]] : [["source", "原版本"], ["target", "目标版本"]]).map(([key, label]) =>
              <Form.Item key={key} name={key} label={label} rules={[{ required: true }]}>
                <InputNumber min={1} precision={0} />
              </Form.Item>)}
            {backfill ? ["date_from", "date_to"].map((key, index) =>
              <Form.Item key={key} name={key} label={index ? "截止日期" : "开始日期"} rules={[{ required: true }]}>
                <Input type="date" />
              </Form.Item>) : (
              <Form.Item name="mode" label="提交模式">
                <Select style={{ width: 165 }} options={[
                  { value: "partial", label: "跳过失败项" },
                  { value: "all_or_nothing", label: "全部通过才提交" },
                ]} />
              </Form.Item>
            )}
          </Space>
          <Space wrap>
            <Button htmlType="submit" type="primary" loading={busy}>{backfill ? "刷新覆盖率" : "预演"}</Button>
            {backfill && <Popconfirm title="按所选区间发起回填？" onConfirm={() => run(() => refresh("start"))}>
              <Button>发起回填</Button>
            </Popconfirm>}
          </Space>
        </Form>
        {!backfill && <Space wrap style={{ marginTop: 16 }}>
          <InputNumber min={1} precision={0} placeholder="批次号" value={batchId} onChange={setBatchId} />
          <Button disabled={!batchId || busy} onClick={() => run(async () => {
            setBatch(await api.get(`/api/lab/rollouts/${batchId}`));
            setNote("");
          })}>查看历史批次</Button>
        </Space>}
      </Card>
      {error && <Alert type="error" showIcon message={error} />}
      {batch && <Card title={`批次 #${batch.rollout_id} · ${batch.factor_name} v${batch.from_version} → v${batch.to_version}`}>
        <Typography.Paragraph>
          <Tag>{batch.status}</Tag>命中 {batch.n_target} · 通过 {batch.n_ok} · 未通过 {batch.n_target - batch.n_ok}
        </Typography.Paragraph>
        <Typography.Paragraph>排除 {batch.scope.excluded.length} · {batch.scope.excluded.map(item => [item.name, item.reason].filter(Boolean).join(" ")).join("、")}</Typography.Paragraph>
        <Typography.Paragraph>隐式跟随 {batch.scope.implicit.length} · {batch.scope.implicit.join("、")}</Typography.Paragraph>
        {batch.items.some(item => item.stale_research) && <Alert type="warning"
          message="因子版本已变动，相关旧研究结论需重新验证" />}
        <Collapse items={batch.items.map(item => ({
          key: item.item_id, label: `${item.strategy_name} · ${item.status}`,
          children: <Space direction="vertical" style={{ maxWidth: "100%" }}>
            {item.skip_reason && <Alert type="warning" message={item.skip_reason}
              description={item.gate_result.review?.detail} />}
            <span>策略版本 v{item.gate_result.version} · {item.gate_result.hash}</span>
            {["baseline", "candidate"].map(key => {
              const metrics = item.gate_result.review?.[key];
              if (!metrics) return null;
              const percent = value => value == null ? "—" : (value * 100).toFixed(2) + "%";
              return <span key={key}>{key === "baseline" ? "原版" : "新版"} ·
                净收益 {percent(metrics.total_return)} · 回撤 {percent(metrics.max_drawdown)} ·
                费用 {metrics.fees} · 交易 {metrics.n_trades} 笔</span>;
            })}
          </Space>,
        }))} />
        {batch.status === "ready" && <Space wrap style={{ marginTop: 16 }}>
          <Input placeholder="审批理由" value={note} onChange={event => setNote(event.target.value)} />
          <Popconfirm title="确认审批本批次？" onConfirm={() => action("approvals")}>
            <Button disabled={!note.trim() || busy || !batch.n_ok}>审批</Button>
          </Popconfirm>
          <Popconfirm title={`确认升级 ${batch.n_ok} 个策略？`} onConfirm={() => action("commit")}>
            <Button type="primary" disabled={!canCommit(batch) || busy}>提交</Button>
          </Popconfirm>
        </Space>}
        {["committed", "partially_committed"].includes(batch.status) &&
          <Popconfirm title="确认追加版本回滚已升级的策略？" onConfirm={() => action("rollback")}>
            <Button danger disabled={busy}>批次回滚</Button>
          </Popconfirm>}
      </Card>}
      {coverage && <Card title={`${report.factor_name} · 覆盖 ${coverage.available_days} / ${coverage.expected_days} 个交易日`}>
        <Progress percent={Number((coverage.coverage * 100).toFixed(2))} />
        {!coverage.expected_days && <Alert type="warning" message="区间内无交易日，请核对日历" />}
        {report.drift_dates?.length > 0 && <Alert type="error" message={`漂移日期：${report.drift_dates.join("、")}`} />}
        {coverage.missing_dates.length > 0 && <Collapse items={[{key:"missing", label:"查看缺失交易日", children:coverage.missing_dates.join("、")}]} />}
        {report.jobs.map(job => <Card key={job.job_id} size="small" style={{ marginTop: 12 }}>
          #{job.job_id} · {job.date_from} 至 {job.date_to} · {job.status}
          <Progress percent={Math.round((job.progress || 0) * 100)} />
          {["queued","running","paused"].includes(job.status) && <Button disabled={busy}
            onClick={() => run(() => refresh(job.status === "paused" ? "resume" : "pause", job.job_id))}>
            {job.status === "paused" ? "续跑" : "暂停"}
          </Button>}
        </Card>)}
      </Card>}
    </Space>
  );
}
