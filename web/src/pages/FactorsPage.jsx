import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  AutoComplete,
  Button,
  Card,
  Col,
  Descriptions,
  Empty,
  Form,
  Input,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import EChart from "../components/EChart.jsx";
import OriginBadge from "../components/OriginBadge.jsx";
import { api, errorText } from "../api.js";

const INDEX_KEYS = new Set(["index", "date", "trade_date"]);

function numericKeys(record) {
  return Object.keys(record || {})
    .filter((key) => !INDEX_KEYS.has(key) && key.trim() !== "" && !Number.isNaN(Number(key)))
    .sort((a, b) => Number(a) - Number(b));
}

function statsCards(stats) {
  return [
    { title: "IC 均值", value: stats?.ic_mean, precision: 4 },
    { title: "IR", value: stats?.ir, precision: 3 },
    { title: "IC>0 占比", value: stats?.ic_positive_ratio, percent: true },
    { title: "样本期数", value: stats?.n_periods, precision: 0 },
  ];
}

function formatPreprocess(preprocess) {
  const steps = preprocess || [];
  if (steps.length === 0) {
    return "无";
  }
  return steps
    .map((step) => (typeof step === "string" ? step : JSON.stringify(step)))
    .join(" → ");
}

export function sourceTypeText(value) {
  if (value === "manual") return "人工维护";
  if (value === "ai") return "AI 生成";
  return "系统生成";
}

export function buildFactorPayload(values) {
  const name = values.name?.trim();
  const displayName = values.display_name?.trim();
  const description = values.description?.trim();
  const funcName = values.func_name?.trim();
  if (!name) {
    throw new Error("英文因子代码不能为空");
  }
  if (!displayName) {
    throw new Error("中文名称不能为空");
  }
  if (!description) {
    throw new Error("详细说明不能为空");
  }
  if (!funcName) {
    throw new Error("计算函数不能为空");
  }
  let params;
  let preprocess;
  try {
    params = JSON.parse(values.params || "{}");
  } catch {
    throw new Error("参数必须是合法的 JSON 对象");
  }
  try {
    preprocess = JSON.parse(values.preprocess || "[]");
  } catch {
    throw new Error("预处理必须是合法的 JSON 字符串数组");
  }
  if (!params || Array.isArray(params) || typeof params !== "object") {
    throw new Error("参数必须是 JSON 对象");
  }
  if (!Array.isArray(preprocess) || preprocess.some((item) => typeof item !== "string")) {
    throw new Error("预处理必须是 JSON 字符串数组");
  }
  return {
    name,
    display_name: displayName,
    description,
    category: values.category,
    func_name: funcName,
    status: values.status,
    params,
    preprocess,
  };
}

export function factorSelectLabel(factor) {
  return `${factor.display_name}（${factor.name}）`;
}

export function buildFactorsUrl(query) {
  const q = query?.trim();
  return q ? `/api/factors?q=${encodeURIComponent(q)}` : "/api/factors";
}

export async function saveFactorRequest(client, factorId, body) {
  if (factorId) return client.patch(`/api/factors/${factorId}`, body);
  return client.post("/api/factors", body);
}

export async function deleteFactorRequest(client, factorId) {
  return client.del(`/api/factors/${factorId}`);
}

export function factorRuleVersion(record) {
  return record.rule_version || `v${record.version}`;
}

export function factorMissingText(flags) {
  return (flags || []).length > 0 ? flags.join("、") : "-";
}

function factorColumns(onEdit, onDelete) {
  return [
    {
      title: "中文名称",
      dataIndex: "display_name",
      width: 200,
      fixed: "left",
      render: (value) => <Typography.Text strong>{value}</Typography.Text>,
    },
    {
      title: "英文因子代码",
      dataIndex: "name",
      width: 200,
      render: (value) => <Typography.Text code>{value}</Typography.Text>,
    },
    {
      title: "来源类型",
      dataIndex: "source_type",
      width: 110,
      render: (value) => (
        <Tag color={value === "manual" ? "purple" : value === "ai" ? "magenta" : "geekblue"}>
          {sourceTypeText(value)}
        </Tag>
      ),
    },
    {
      title: "来源标识",
      key: "origin_badge",
      width: 150,
      render: (_, record) => <OriginBadge item={record} />,
    },
    {
      title: "类别",
      dataIndex: "category",
      width: 100,
      render: (value) => <Tag color="blue">{value}</Tag>,
    },
    { title: "版本", dataIndex: "version", width: 80, render: (value) => `v${value}` },
    {
      title: "规则版本",
      dataIndex: "rule_version",
      width: 100,
      render: (_, record) => factorRuleVersion(record),
    },
    {
      title: "缺失数据",
      dataIndex: "data_missing_flags",
      width: 140,
      render: (value) => factorMissingText(value),
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 90,
      render: (value) => <Tag color={value === "active" ? "green" : "default"}>{value}</Tag>,
    },
    {
      title: "参数",
      dataIndex: "params",
      width: 200,
      render: (value) => <code>{JSON.stringify(value || {})}</code>,
    },
    { title: "预处理", dataIndex: "preprocess", width: 180, render: formatPreprocess },
    {
      title: "函数名",
      dataIndex: "func_name",
      width: 260,
      render: (value) => <Typography.Text code>{value}</Typography.Text>,
    },
    {
      title: "操作",
      key: "actions",
      width: 130,
      fixed: "right",
      render: (_, record) => (
        <Space size={4}>
          <Button
            type="link"
            size="small"
            onClick={(event) => {
              event.stopPropagation();
              onEdit(record);
            }}
          >
            编辑
          </Button>
          <Popconfirm
            title={`删除因子“${record.name}”？`}
            description={record.source_type === "system" ? "系统因子可能在下次注册流程中重新生成。" : "删除后不再参与后续因子计算。"}
            okText="删除"
            cancelText="取消"
            okButtonProps={{ danger: true }}
            onConfirm={() => onDelete(record)}
          >
            <Button type="link" size="small" danger onClick={(event) => event.stopPropagation()}>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];
}

export default function FactorsPage() {
  const [form] = Form.useForm();
  const [factors, setFactors] = useState([]);
  const [factorId, setFactorId] = useState(null);
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorFactor, setEditorFactor] = useState(null);
  const [saving, setSaving] = useState(false);
  const [searchInput, setSearchInput] = useState("");
  const [query, setQuery] = useState("");

  const loadFactors = useCallback(async (search = "") => {
    try {
      const rows = await api.get(buildFactorsUrl(search));
      setFactors(rows);
      setFactorId((current) => (
        rows.some((row) => row.factor_id === current) ? current : (rows[0]?.factor_id ?? null)
      ));
    } catch (error) {
      message.error(`加载因子库失败：${errorText(error)}`);
    }
  }, []);

  useEffect(() => {
    void loadFactors();
  }, [loadFactors]);

  const searchFactors = (value) => {
    const normalized = value.trim();
    setSearchInput(value);
    setQuery(normalized);
    void loadFactors(normalized);
  };

  const changeSearch = (event) => {
    const value = event.target.value;
    setSearchInput(value);
    if (!value && query) {
      setQuery("");
      void loadFactors();
    }
  };

  useEffect(() => {
    if (!factorId) {
      setPayload(null);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    api
      .get(`/api/factors/${factorId}/ic`)
      .then((data) => {
        if (!cancelled) {
          setPayload(data);
        }
      })
      .catch((error) => {
        if (!cancelled) {
          message.error(`加载因子诊断失败：${errorText(error)}`);
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [factorId]);

  const functionOptions = useMemo(() => (
    [...new Set(factors.map((row) => row.func_name))].map((value) => ({ value }))
  ), [factors]);

  const openCreate = () => {
    setEditorFactor(null);
    form.setFieldsValue({
      name: "",
      display_name: "",
      description: "",
      category: "tech",
      func_name: functionOptions[0]?.value || "quant.factor.factors.momentum.momentum_20",
      status: "active",
      params: '{"window": 20}',
      preprocess: '["winsorize", "zscore"]',
    });
    setEditorOpen(true);
  };

  const openEdit = (record) => {
    setEditorFactor(record);
    form.setFieldsValue({
      ...record,
      params: JSON.stringify(record.params || {}, null, 2),
      preprocess: JSON.stringify(record.preprocess || [], null, 2),
    });
    setEditorOpen(true);
  };

  const saveFactor = async (values) => {
    setSaving(true);
    try {
      const body = buildFactorPayload(values);
      const saved = await saveFactorRequest(api, editorFactor?.factor_id, body);
      setEditorOpen(false);
      setPayload((current) => (current ? { ...current, factor: saved } : current));
      message.success(editorFactor ? "因子已更新" : "人工因子已创建");
      await loadFactors(query);
    } catch (error) {
      message.error(`保存因子失败：${errorText(error)}`);
    } finally {
      setSaving(false);
    }
  };

  const removeFactor = async (record) => {
    try {
      await deleteFactorRequest(api, record.factor_id);
      message.success(`因子“${record.name}”已删除`);
      await loadFactors(query);
    } catch (error) {
      message.error(`删除因子失败：${errorText(error)}`);
    }
  };

  const factor = payload?.factor ?? factors.find((row) => row.factor_id === factorId);
  const stats = payload?.ic_stats?.[0];

  const decileOption = useMemo(() => {
    const record = payload?.decile_returns?.[0];
    if (!record) {
      return null;
    }
    const keys = numericKeys(record);
    if (keys.length === 0) {
      return null;
    }
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 48, right: 20, top: 30, bottom: 30 },
      xAxis: { type: "category", data: keys.map((key) => `D${key}`) },
      yAxis: { type: "value", axisLabel: { formatter: (value) => `${(value * 100).toFixed(1)}%` } },
      series: [
        {
          name: "平均收益",
          type: "bar",
          data: keys.map((key) => Number(record[key])),
          itemStyle: { color: "#2f6fed" },
        },
      ],
    };
  }, [payload]);

  const decayOption = useMemo(() => {
    const record = payload?.decay_curve?.[0];
    if (!record) {
      return null;
    }
    const keys = numericKeys(record);
    if (keys.length === 0) {
      return null;
    }
    return {
      tooltip: { trigger: "axis" },
      grid: { left: 48, right: 20, top: 30, bottom: 30 },
      xAxis: {
        type: "category",
        data: keys.map((key) => `${key}日`),
        name: "持有期",
      },
      yAxis: { type: "value", name: "IC" },
      series: [
        {
          name: "衰减 IC",
          type: "line",
          smooth: true,
          data: keys.map((key) => Number(record[key])),
          areaStyle: { opacity: 0.12 },
          itemStyle: { color: "#13a8a8" },
        },
      ],
    };
  }, [payload]);

  const rollingOption = useMemo(() => {
    const records = payload?.rolling_ic ?? [];
    if (records.length === 0) {
      return null;
    }
    const dateKey = ["date", "trade_date", "index"].find((key) => key in records[0]);
    const valueKeys = Object.keys(records[0]).filter((key) => key !== dateKey);
    return {
      tooltip: { trigger: "axis" },
      legend: { top: 0 },
      grid: { left: 48, right: 20, top: 42, bottom: 30 },
      xAxis: { type: "category", data: records.map((row) => row[dateKey]) },
      yAxis: { type: "value" },
      series: valueKeys.map((key) => ({
        name: `${key} 日窗口`,
        type: "line",
        showSymbol: false,
        data: records.map((row) => row[key]),
      })),
    };
  }, [payload]);

  const plateau = payload?.parameter_plateau ?? [];

  const reviewColumns = [
    { title: "复核日期", dataIndex: "review_date" },
  ];

  return (
    <div className="page-stack">
      <Card
        title="因子库"
        extra={(
          <Space wrap>
            <Input.Search
              allowClear
              enterButton="搜索"
              placeholder="搜索名称或说明"
              value={searchInput}
              onChange={changeSearch}
              onSearch={searchFactors}
              style={{ width: 280 }}
            />
            <Typography.Text type="secondary">共 {factors.length} 个因子</Typography.Text>
            <Button type="primary" onClick={openCreate}>新增人工因子</Button>
          </Space>
        )}
      >
        <Alert
          type="info"
          showIcon
          message="因子注册管理与诊断"
          description="人工因子复用 quant.factor.factors 中已有的计算函数，可维护名称、类别、参数、预处理和状态，统一标注为“人工维护”；代码注册和日终链路生成的因子标注为“系统生成”。计算函数、参数或预处理变化会自动提升版本。点击下表任意一行，可联动查看 IC、分层、衰减与滚动诊断。"
          style={{ marginBottom: 16 }}
        />
        <Table
          size="small"
          rowKey="factor_id"
          dataSource={factors}
          columns={factorColumns(openEdit, removeFactor)}
          scroll={{ x: 1600 }}
          pagination={{ defaultPageSize: 10, showSizeChanger: false, hideOnSinglePage: true }}
          locale={{
            emptyText: <Empty description={query ? "无匹配因子" : "因子库为空，请先注册因子"} />,
          }}
          rowSelection={{
            type: "radio",
            selectedRowKeys: factorId === null ? [] : [factorId],
            onChange: (keys) => setFactorId(keys[0]),
          }}
          onRow={(record) => ({
            onClick: () => setFactorId(record.factor_id),
            style: { cursor: "pointer" },
          })}
        />
      </Card>

      <Card title="单因子诊断">
        <div className="toolbar">
          <Select
            showSearch
            style={{ minWidth: 320 }}
            placeholder="选择因子"
            value={factorId ?? undefined}
            onChange={setFactorId}
            optionFilterProp="label"
            options={factors.map((row) => ({
              value: row.factor_id,
              label: factorSelectLabel(row),
            }))}
            notFoundContent={(
              <Empty description={query ? "无匹配因子" : "因子库为空，请先注册因子"} />
            )}
          />
          {factor ? (
            <Space wrap>
              <Tag
                color={
                  factor.source_type === "manual"
                    ? "purple"
                    : factor.source_type === "ai"
                      ? "magenta"
                      : "geekblue"
                }
              >
                {sourceTypeText(factor.source_type)}
              </Tag>
              <OriginBadge item={factor} />
              <Tag color="blue">{factor.category}</Tag>
              <Typography.Text type="secondary">{factor.func_name}</Typography.Text>
            </Space>
          ) : null}
        </div>
      </Card>

      {!query && factors.length === 0 ? (
        <Alert
          type="info"
          showIcon
          message="因子库为空"
          description="运行因子注册/日终链路后，这里会显示 IC、分层、衰减与滚动诊断。"
        />
      ) : null}

      {stats ? (
        <div className="stat-grid">
          {statsCards(stats).map((item) => (
            <Card key={item.title} loading={loading}>
              <Statistic
                title={item.title}
                value={item.value ?? 0}
                precision={item.precision}
                formatter={
                  item.percent
                    ? (value) => `${(Number(value) * 100).toFixed(1)}%`
                    : undefined
                }
              />
            </Card>
          ))}
        </div>
      ) : payload ? (
        <Alert
          type="warning"
          showIcon
          message="该因子尚未生成诊断结果"
          description="运行 scripts/compute_factor_diagnostics.py 生成 IC、分层、衰减与滚动诊断后再查看。"
        />
      ) : null}

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={12}>
          <Card title="十分组分层收益（首期持有）">
            {decileOption ? (
              <EChart option={decileOption} height={300} />
            ) : (
              <Empty description="尚无分层诊断结果" />
            )}
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="IC 衰减曲线">
            {decayOption ? (
              <EChart option={decayOption} height={300} />
            ) : (
              <Empty description="尚无衰减诊断结果" />
            )}
          </Card>
        </Col>
        <Col xs={24}>
          <Card title="滚动 IC（1y / 6m / 3m）">
            {rollingOption ? (
              <EChart option={rollingOption} height={320} />
            ) : (
              <Empty description="尚无滚动诊断结果" />
            )}
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="参数高原">
            {plateau.length > 0 ? (
              <pre style={{ margin: 0, maxHeight: 280, overflow: "auto" }}>
                {JSON.stringify(plateau, null, 2)}
              </pre>
            ) : (
              <Empty description="尚无参数高原分析（运行诊断脚本生成）" />
            )}
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="复核提示">
            {payload?.review_flags?.length ? (
              <Table
                size="small"
                rowKey="review_date"
                pagination={{ defaultPageSize: 8 }}
                dataSource={payload.review_flags}
                columns={reviewColumns}
              />
            ) : (
              <Empty description="暂无触发复核的日期" />
            )}
          </Card>
        </Col>
      </Row>

      {factor ? (
        <Card title="因子规格">
          <Descriptions size="small" column={{ xs: 1, md: 3 }}>
            <Descriptions.Item label="因子 ID">{factor.factor_id}</Descriptions.Item>
            <Descriptions.Item label="中文名称">{factor.display_name}</Descriptions.Item>
            <Descriptions.Item label="英文因子代码">{factor.name}</Descriptions.Item>
            <Descriptions.Item label="来源类型">
              {sourceTypeText(factor.source_type)}
            </Descriptions.Item>
            <Descriptions.Item label="版本">v{factor.version}</Descriptions.Item>
            <Descriptions.Item label="预处理">
              {formatPreprocess(factor.preprocess)}
            </Descriptions.Item>
            <Descriptions.Item label="参数" span={2}>
              <code>{JSON.stringify(factor.params || {})}</code>
            </Descriptions.Item>
            <Descriptions.Item label="详细说明" span={3}>
              <Typography.Paragraph
                style={{ marginBottom: 0, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
              >
                {factor.description || "暂无详细说明"}
              </Typography.Paragraph>
            </Descriptions.Item>
          </Descriptions>
        </Card>
      ) : null}

      <Modal
        title={editorFactor ? `编辑因子“${editorFactor.name}”` : "新增人工因子"}
        open={editorOpen}
        onCancel={() => setEditorOpen(false)}
        onOk={() => form.submit()}
        okText={editorFactor ? "保存修改" : "创建因子"}
        cancelText="取消"
        confirmLoading={saving}
        destroyOnHidden
        width={640}
      >
        <Alert
          type="info"
          showIcon
          message={editorFactor ? `来源类型：${sourceTypeText(editorFactor.source_type)}` : "来源类型：人工维护"}
          description="仅允许引用 quant.factor.factors 包内已经实现的计算函数，不支持在页面粘贴或执行 Python 代码。"
          style={{ marginBottom: 16 }}
        />
        <Form form={form} layout="vertical" onFinish={saveFactor} requiredMark="optional">
          <Form.Item
            name="display_name"
            label="中文名称"
            rules={[{ required: true, whitespace: true, max: 128 }]}
          >
            <Input placeholder="例如：60 日动量" maxLength={128} />
          </Form.Item>
          <Form.Item name="name" label="英文因子代码" rules={[{ required: true, whitespace: true, max: 64 }]}>
            <Input placeholder="例如：manual_momentum_60" maxLength={64} />
          </Form.Item>
          <Form.Item
            name="description"
            label="详细说明"
            rules={[{ required: true, whitespace: true, max: 4000 }]}
            extra="请说明因子定义、计算方法、数据来源，以及数值高低或方向变化所代表的判断意义。"
          >
            <Input.TextArea
              rows={4}
              maxLength={4000}
              placeholder="说明因子定义、计算方法、数据来源及判断意义"
            />
          </Form.Item>
          <Row gutter={16}>
            <Col span={12}>
              <Form.Item name="category" label="因子类别" rules={[{ required: true }]}>
                <Select
                  options={[
                    { value: "tech", label: "tech · 量价技术" },
                    { value: "fundamental", label: "fundamental · 基本面" },
                    { value: "capital", label: "capital · 资金" },
                    { value: "alt", label: "alt · 另类" },
                  ]}
                />
              </Form.Item>
            </Col>
            <Col span={12}>
              <Form.Item name="status" label="状态" rules={[{ required: true }]}>
                <Select
                  options={[
                    { value: "active", label: "active · 启用" },
                    { value: "review", label: "review · 复核" },
                    { value: "retired", label: "retired · 停用" },
                  ]}
                />
              </Form.Item>
            </Col>
          </Row>
          <Form.Item name="func_name" label="计算函数" rules={[{ required: true, whitespace: true, max: 64 }]}>
            <AutoComplete
              options={functionOptions}
              placeholder="quant.factor.factors.momentum.momentum_20"
              showSearch
            />
          </Form.Item>
          <Form.Item name="params" label="参数（JSON 对象）" rules={[{ required: true }]}>
            <Input.TextArea rows={5} spellCheck={false} style={{ fontFamily: "monospace" }} />
          </Form.Item>
          <Form.Item name="preprocess" label="预处理（JSON 字符串数组）" rules={[{ required: true }]}>
            <Input.TextArea rows={4} spellCheck={false} style={{ fontFamily: "monospace" }} />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  );
}
