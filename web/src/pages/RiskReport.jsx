import { useEffect, useState } from "react";
import { Alert, Button, Form, Input, Select, Space, Table, Typography } from "antd";
import { api, errorText } from "../api.js";

const percent = value => value == null ? "—" : (value * 100).toFixed(2) + "%";
const columns = [
  { title: "交易日", dataIndex: "day" },
  ...[["style_and_country", "风格与国家"], ["industry", "行业"], ["specific", "特质"], ["total", "总收益"]]
    .map(([dataIndex, title]) => ({ dataIndex, title, render: percent })),
];

export function AttributionTable({ report }) {
  const ratio = report.specific_volatility_ratio;
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Typography.Text>
        版本 #{report.version} · {report.day} 至 {report.end}
        {report.degraded && " · 模型降级，仅供归因"}
      </Typography.Text>
      <Typography.Text type={ratio != null && ratio >= 0.3 ? "warning" : undefined}>
        特质波动 / 总波动 {percent(ratio)}
        {ratio == null ? "（样本不足或总波动为零）" : ratio >= 0.3 ? "（未低于 30%）" : ""}
      </Typography.Text>
      <Table size="small" columns={columns} rowKey="day" scroll={{ x: 560 }}
        dataSource={[{ day: "区间累计", ...report.contributions }, ...report.daily]} />
    </Space>
  );
}

export default function RiskReport() {
  const [options, setOptions] = useState(null);
  const [report, setReport] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let active = true;
    Promise.all([api.get("/api/lab/risk-model"), api.get("/api/strategies")])
      .then(([{ versions }, strategies]) => {
        if (active) setOptions({
          models: versions.filter(v => v.status !== "retired").map(v => ({
            value: v.version_id, label: "#" + v.version_id + " · " + v.effective_date +
              (v.status === "degraded" ? " · 降级" : ""),
          })),
          strategies: strategies.map(s => ({ value: s.strategy_id, label: s.name + " #" + s.strategy_id })),
        });
      })
      .catch(e => { if (active) setError(errorText(e)); });
    return () => { active = false; };
  }, [retry]);

  async function query({ version, strategy_id, day, end }) {
    setReport(null);
    setError("");
    setBusy(true);
    try {
      setReport(await api.get("/api/lab/risk-model/" + version + "/attribution",
        { strategy_id, day, end: end || day }));
    } catch (e) {
      setError(errorText(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Typography.Text type="secondary">
        按前一交易日信号权重和后复权收盘价计算，固定模型暴露，等权截面回归。最多 252 个交易日，不含交易费用。
      </Typography.Text>
      {error && <Alert type="error" message={error} action={!options &&
        <Button onClick={() => { setError(""); setRetry(retry + 1); }}>重试</Button>} />}
      {options && !options.models.length && <Alert type="info" message="暂无可用风险模型" />}
      <Form layout="inline" disabled={busy || !options?.models.length} onFinish={query}
        onValuesChange={() => { setReport(null); setError(""); }}>
        <Form.Item name="strategy_id" label="策略" rules={[{ required: true }]}>
          <Select style={{ width: 190 }} options={options?.strategies} />
        </Form.Item>
        <Form.Item name="version" label="版本" rules={[{ required: true }]}>
          <Select style={{ width: 210 }} options={options?.models} />
        </Form.Item>
        <Form.Item name="day" label="起始日" rules={[{ required: true }]}><Input type="date" /></Form.Item>
        <Form.Item name="end" label="结束日"><Input type="date" /></Form.Item>
        <Button htmlType="submit" loading={busy}>查询归因</Button>
      </Form>
      {report && <AttributionTable report={report} />}
    </Space>
  );
}
