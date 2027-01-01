import { useState } from "react";
import { Alert, Button, Form, InputNumber, Space, Table, Typography } from "antd";
import { api, errorText } from "../api.js";

const percent = value => value == null ? "—" : (value * 100).toFixed(2) + "%";

function arm(key, title) {
  return {
    title,
    children: [
      ["nav", "净值"], ["return", "收益率"], ["turnover", "换手"],
      ["fees", "费用"], ["exposure", "仓位"], ["manual", "人工接管"],
      ["ic", "榜内 Rank IC"], ["ic_n", "样本数"],
    ].map(([field, label]) => ({
      title: label, dataIndex: [key, field], key: key + field,
      render: ["return", "turnover", "exposure"].includes(field)
        ? percent : value => value?.toLocaleString("zh-CN") ?? "—",
    })),
  };
}

const columns = [
  { title: "交易日", dataIndex: "trade_date", width: 110, fixed: "left" },
  { title: "收益差", dataIndex: "delta", render: (value, row) =>
    <Typography.Text type={row.alert ? "danger" : undefined}>{percent(value)}</Typography.Text> },
  { title: "费前收益差", dataIndex: "before_fee_delta", render: percent },
  { title: "费用贡献", dataIndex: "fee_contribution", render: percent },
  arm("baseline", "原策略"), arm("candidate", "候选策略"),
];

export default function ShadowReport() {
  const [report, setReport] = useState(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function query(values) {
    setError("");
    setReport(null);
    setBusy(true);
    try {
      setReport(await api.get("/api/lab/shadow", values));
    } catch (failure) {
      setError(errorText(failure));
    } finally {
      setBusy(false);
    }
  }
  return (
    <Space direction="vertical" style={{ width: "100%", minWidth: 0 }}>
      <Form layout="inline" disabled={busy} onFinish={query} onValuesChange={() => setReport(null)}>
        {["baseline", "candidate"].map(key =>
          <Form.Item key={key} name={key} label={key === "baseline" ? "原策略 ID" : "候选策略 ID"}
            rules={[{ required: true, message: "请填写策略 ID" }]}>
            <InputNumber min={1} precision={0} />
          </Form.Item>)}
        <Button type="primary" htmlType="submit" loading={busy}>对比模拟组合</Button>
      </Form>
      {error && <Alert type="error" message={error} />}
      {report && <>
        <Alert type="info" message={`${report.method === "published_shadow" ? "发布后双臂模拟" : "按历史信号回放"}，未验证真实成交。收益差绝对值超过 2% 时标红。`}
          description="榜内 Rank IC 按收益实现日展示，比较前一交易日入选分数与次日收益。样本少于 3 只或无差异时留空。" />
        {!report.aligned && <Alert type="warning" message="日期未对齐，暂停收益差计算和晋级计时" />}
        <Typography.Text>
          有效交易日 {report.promotion.sessions} · 20 日流程{report.promotion.process_passed ? "通过" : "未通过"}
          {" · "}三个月阶段{report.promotion.stage_passed ? "通过" : "未通过"}
        </Typography.Text>
        <Typography.Paragraph style={{ overflowWrap: "anywhere" }}>
          待核验项 {report.promotion.missing.join("、") || "无"}<br />
          成本版本（原 / 候选）{report.cost_parameters.map(item =>
            item.cost_model?.version?.slice(0, 12) || "未记录").join(" / ")}
        </Typography.Paragraph>
        {report.buckets && <Typography.Paragraph>
          候选领先超过 2% 的有 {report.buckets.above} 日，落后超过 2% 的有 {report.buckets.below} 日，
          差距在 2% 内的有 {report.buckets.within} 日，无法比较 {report.buckets.unavailable} 日。
          费前收益差包含滑点，加上费用贡献等于净收益差。
        </Typography.Paragraph>}
        <Table columns={columns} dataSource={[...report.daily].reverse()} size="small"
          scroll={{ x: 2050 }} rowKey="trade_date" pagination={{ defaultPageSize: 10 }} />
      </>}
    </Space>
  );
}
