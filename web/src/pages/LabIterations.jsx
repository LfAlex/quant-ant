import { useEffect, useState } from "react";
import { Alert, Button, Card, DatePicker, Descriptions, Form, Input, InputNumber, Modal, Select, Space, Table, Tag, Typography } from "antd";
import { useNavigate } from "react-router-dom";
import { errorText, labCreate, labIterations } from "../api.js";

const windows = [
  ["research_window", "研究期"],
  ["select_window", "独立选择期"],
  ["shadow_window", "模拟对照期"],
];

export function NewResearch() {
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const [form] = Form.useForm();
  const navigate = useNavigate();

  async function save(values) {
    setSaving(true);
    setError(null);
    const protocol = {
      agent: true,
      max_rounds: values.rounds,
      rebalance: values.rebalance,
      seed: 42,
      min_coverage: 0.8,
      max_correlation: 0.9,
      fee_multiplier_stress: [1],
    };
    for (const [key] of windows) {
      protocol[key] = values[key].map((day) => day.format("YYYY-MM-DD"));
    }
    try {
      const project = await labCreate({
        name: values.name,
        goal: values.goal,
        base_strategy_id: values.strategy,
        budget: { trials: values.rounds, cost_cny: values.cost },
        protocol,
      });
      navigate(`/lab/campaigns/${project.campaign_id}`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSaving(false);
    }
  }

  return (
    <>
      <Button type="primary" onClick={() => setOpen(true)}>新建模型研究</Button>
      <Modal title="新建模型研究" open={open} onCancel={() => setOpen(false)}
        okText="创建草稿" cancelText="取消" confirmLoading={saving} onOk={() => form.submit()}>
        {error && <Alert showIcon type="error" message={error} />}
        <Form form={form} layout="vertical" onFinish={save}
          initialValues={{ rounds: 5, rebalance: "daily", cost: 10 }}>
          <Form.Item name="name" label="项目名称" rules={[{ required: true, whitespace: true }]}>
            <Input maxLength={80} />
          </Form.Item>
          <Form.Item name="goal" label="优化目标" rules={[{ required: true, whitespace: true }]}>
            <Input.TextArea maxLength={1000} rows={2} />
          </Form.Item>
          <Space wrap>
            <Form.Item name="strategy" label="启用策略 ID" rules={[{ required: true }]}>
              <InputNumber min={1} precision={0} />
            </Form.Item>
            <Form.Item name="rebalance" label="调仓频率" rules={[{ required: true }]}>
              <Select style={{ width: 105 }} options={[
                { value: "daily", label: "每日" }, { value: "weekly", label: "每周" },
                { value: "monthly", label: "每月" },
              ]} />
            </Form.Item>
            <Form.Item name="rounds" label="轮次上限" rules={[{ required: true }]}>
              <InputNumber min={1} max={50} precision={0} />
            </Form.Item>
            <Form.Item name="cost" label="预算（元）" rules={[{ required: true }]}>
              <InputNumber min={0.01} precision={2} />
            </Form.Item>
          </Space>
          {windows.map(([key, label]) => (
            <Form.Item key={key} name={key} label={label} rules={[{ required: true }]}>
              <DatePicker.RangePicker style={{ width: "100%" }} />
            </Form.Item>
          ))}
          <Typography.Text type="secondary">
            三段日期依次排列，互不重叠。选择期和模拟对照期各需至少 20 个交易日。启动后将向配置的模型发送研究数据。
          </Typography.Text>
        </Form>
      </Modal>
    </>
  );
}

function percent(value) {
  return value == null ? "—" : (Number(value) * 100).toFixed(2) + "%";
}

const actions = { patch_config: "调整配置", adjust_weights: "调整权重", propose_factor: "新增因子",
  mutate_factor: "变异因子", drop_factor: "移除因子" };

export function Iterations({ campaign, reload }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const navigate = useNavigate();
  const id = campaign.campaign_id;
  useEffect(() => {
    let active = true;
    let timer;
    async function refresh() {
      try {
        const result = await labIterations(id);
        if (active) {
          setData(result);
          setError(null);
          if (result.campaign_status !== campaign.status) {
            reload();
          } else if (campaign.status === "running") {
            timer = setTimeout(refresh, 8000);
          }
        }
      } catch (err) {
        if (active) setError(errorText(err));
      }
    }
    setData(null);
    refresh();
    return () => { active = false; clearTimeout(timer); };
  }, [id, campaign.status, reload]);
  if (error) return <Alert type="error" message={error} />;
  if (!data) return <Card loading />;
  const feedback = data.next_day;
  return (
    <Card title="模型迭代与次日反馈">
      <Table size="small" rowKey="round_no" dataSource={data.turns} pagination={{ defaultPageSize: 5 }}
        scroll={{ x: 560 }} expandable={{ expandedRowRender: (row) => (
          <Descriptions size="small" column={1}>
            <Descriptions.Item label="研究依据">{row.reason || "—"}</Descriptions.Item>
            <Descriptions.Item label="模型">{row.model} · {row.tokens_in} 输入 / {row.tokens_out} 输出 · {row.price_version}</Descriptions.Item>
            {Object.entries({ 方案: row.proposal, 归因: row.attribution, 因子: row.factor_review,
              基线差异: row.comparison, 独立验证: row.promotion }).map(([key, value]) => value &&
              <Descriptions.Item key={key} label={key}><pre style={{ whiteSpace: "pre-wrap" }}>{JSON.stringify(value, null, 2)}</pre></Descriptions.Item>)}
          </Descriptions>
        ) }}
        columns={[
          { title: "轮次", dataIndex: "round_no" },
          { title: "候选", render: (_, row) => row.trial_id ?
            <Typography.Link onClick={() => navigate(`/lab/trials/${row.trial_id}`)}>{actions[row.action_type] || row.action_type} #{row.trial_id}</Typography.Link> : "—" },
          { title: "状态", render: (_, row) => row.error_code || row.status || row.price_version },
          { title: "收益差", render: (_, row) => percent(row.comparison?.delta?.total_return) },
          { title: "晋级", render: (_, row) => row.promotion?.eligible ?
            <Tag color="green">待审核</Tag> : row.promotion?.requires_factor_review ?
              "因子待审核" : row.status === "scored" ? "未通过" : "—" },
          { title: "费用（元）", dataIndex: "cost_cny" },
        ]} />
      {data.notes.slice(0, 3).map((note, index) =>
        <div key={index}><Typography.Text type="secondary">{note.claim}</Typography.Text></div>)}
      <Typography.Title level={5}>策略 #{data.strategy_id} · 次日观察计划</Typography.Title>
      <Table rowKey="symbol" scroll={{ x: 650 }} size="small" pagination={{ defaultPageSize: 5 }} dataSource={feedback.plan}
        locale={{ emptyText: "最近交易日暂无选股信号" }}
        columns={[
          { title: "信号日", dataIndex: "trade_date" }, { title: "执行日", dataIndex: "target_date" },
          { title: "代码", dataIndex: "symbol" }, { title: "计划", dataIndex: "action" },
          { title: "目标权重", dataIndex: "weight", render: percent },
          { title: "确认条件", render: (_, row) => JSON.stringify(row.conditions || {}) },
        ]} />
      {Object.entries(feedback.by_reason || {}).map(([key, group]) =>
        <div key={key}>{key} · {group.count} 条 · 次日均值 {percent(group.mean)}</div>)}
      {Object.entries(feedback.by_confirmation).map(([key, group]) =>
        <div key={key}>{key === "True" ? "确认通过" : "未通过"} · {group.count} 条 · 次日均值 {percent(group.mean)} · 胜率 {percent(group.win_rate)}</div>)}
    </Card>
  );
}
