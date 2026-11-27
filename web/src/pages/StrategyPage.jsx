import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Divider,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { QuestionCircleOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";
import LineageModal from "../components/LineageModal.jsx";

const STATUS_OPTIONS = [
  { value: "draft", label: "draft（草稿）" },
  { value: "active", label: "active（生效）" },
  { value: "retired", label: "retired（退役）" },
];

const STATUS_COLORS = { draft: "default", active: "success", retired: "warning" };

export function strategyStatusRequest(strategyId, status) {
  return {
    path: `/api/strategies/${strategyId}/status`,
    body: { status },
  };
}

export function strategyDeleteUrl(strategyId) {
  return `/api/strategies/${strategyId}`;
}

export function strategyStatusText(status) {
  return status === "active" ? "已激活" : "未激活";
}

export function strategyStatusLabel(status) {
  return `${strategyStatusText(status)}（${status}）`;
}

const BOARD_OPTIONS = ["主板", "创业板", "科创板", "北交所"].map((value) => ({
  value,
  label: value,
}));

const WEIGHTING_OPTIONS = [
  { value: "fixed", label: "固定权重" },
  { value: "equal", label: "等权" },
  { value: "ic_weighted", label: "IC 加权" },
];

const DEAL_OPTIONS = [
  { value: "T1_open", label: "T+1 开盘" },
  { value: "current_bar", label: "当根 K 线" },
];

export const PREPROCESS_OPTIONS = [
  { value: "winsorize", label: "MAD 去极值" },
  { value: "zscore", label: "Z-score 标准化" },
  { value: "negate", label: "取反" },
  { value: "fill_nan_median", label: "截面中位数填充" },
  { value: "neutralize_industry", label: "行业中性化" },
  { value: "neutralize_size", label: "市值中性化" },
];

const PREPROCESS_HELP = (
  <div style={{ maxWidth: 430 }}>
    <div>在每个交易日截面上，按所选先后顺序处理当前因子，处理后再按权重合成分数。</div>
    <div style={{ marginTop: 6 }}>用于去极值、统一量纲、调整方向、填补缺失及剔除行业/市值影响；不会修改原始行情，也不是股票池过滤。</div>
    <div style={{ marginTop: 6 }}>例如：MAD 去极值 → Z-score 标准化 → 行业中性化。顺序会影响结果。</div>
  </div>
);

export function strategyFactorOptions(factors) {
  return factors.map((factor) => ({
    value: factor.name,
    label: `${factor.display_name}（${factor.name}） · ${factor.category}`,
  }));
}

export function strategyFactorFilterOption(input, option) {
  return String(option?.label ?? option?.value ?? "")
    .toLowerCase()
    .includes(input.trim().toLowerCase());
}

export function strategyIndustryOptions(industries, ...selectedGroups) {
  const names = [industries, ...selectedGroups]
    .flatMap((group) => Array.isArray(group) ? group : [])
    .filter(Boolean);
  return [...new Set(names)]
    .sort((left, right) => left.localeCompare(right, "zh-CN"))
    .map((value) => ({ value, label: value }));
}

function defaultConfig(name = "新策略") {
  return {
    name,
    universe: "全A可交易",
    factors: [],
    filters: {
      board: null,
      st: false,
      suspend: false,
      limit: false,
      mktcap: null,
      industry_exclude: [],
      industry_include: null,
      roe_min: null,
      debt_ratio_max: null,
    },
    selection: {
      top_n: 30,
      max_weight: 1.0,
      turnover_cap: null,
      weighting: "fixed",
      ic_lookback_days: 60,
    },
    backtest: {
      start: "2019-01-01",
      end: "2025-12-31",
      benchmark: "000300.SH",
      deal: "T1_open",
      fee: 0.0003,
      stamp: 0.0005,
      slippage: 0.001,
      participation_cap: 0.1,
      initial_cash: 1000000,
    },
  };
}

function cleanObject(value) {
  if (Array.isArray(value)) {
    return value.map(cleanObject);
  }
  if (value && typeof value === "object" && !dayjs.isDayjs(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, cleanObject(item)])
    );
  }
  return value;
}

export function configFromForm(values) {
  const filters = values.filters || {};
  const selection = values.selection || {};
  const backtest = values.backtest || {};
  const mktcap = filters.mktcap;
  const mktcapValue =
    Array.isArray(mktcap) && mktcap[0] !== null && mktcap[0] !== undefined &&
    mktcap[1] !== null && mktcap[1] !== undefined
      ? [Number(mktcap[0]), Number(mktcap[1])]
      : null;
  return cleanObject({
    name: (values.name || "").trim(),
    universe: values.universe,
    factors: (values.factors || []).map((item) => ({
      name: item?.name,
      weight: item?.weight === undefined ? undefined : Number(item.weight),
      pre: item?.pre || [],
    })),
    filters: {
      board: filters.board && filters.board.length > 0 ? filters.board : null,
      st: Boolean(filters.st),
      suspend: Boolean(filters.suspend),
      limit: Boolean(filters.limit),
      mktcap: mktcapValue,
      industry_exclude: filters.industry_exclude || [],
      industry_include:
        filters.industry_include && filters.industry_include.length > 0
          ? filters.industry_include
          : null,
      roe_min: filters.roe_min ?? null,
      debt_ratio_max: filters.debt_ratio_max ?? null,
    },
    selection: {
      top_n: selection.top_n,
      max_weight: selection.max_weight,
      turnover_cap: selection.turnover_cap ?? null,
      weighting: selection.weighting,
      ic_lookback_days: selection.ic_lookback_days,
    },
    backtest: {
      start: backtest.start ? backtest.start.format("YYYY-MM-DD") : undefined,
      end: backtest.end ? backtest.end.format("YYYY-MM-DD") : undefined,
      benchmark: backtest.benchmark,
      deal: backtest.deal,
      fee: backtest.fee,
      stamp: backtest.stamp,
      slippage: backtest.slippage,
      participation_cap: backtest.participation_cap,
      initial_cash: backtest.initial_cash,
    },
  });
}

function formValuesFromConfig(config) {
  return {
    ...config,
    filters: { ...config.filters, mktcap: config.filters?.mktcap ?? null },
    backtest: {
      ...config.backtest,
      start: config.backtest?.start ? dayjs(config.backtest.start) : undefined,
      end: config.backtest?.end ? dayjs(config.backtest.end) : undefined,
    },
  };
}

function MktcapRange({ value, onChange }) {
  const current = Array.isArray(value) ? value : [null, null];
  const update = (index, next) => {
    const copy = [...current];
    copy[index] = next;
    onChange?.(copy);
  };
  return (
    <Space.Compact style={{ width: "100%" }}>
      <InputNumber
        min={0}
        placeholder="下限"
        value={current[0]}
        onChange={(next) => update(0, next)}
        style={{ width: "50%" }}
      />
      <InputNumber
        min={0}
        placeholder="上限"
        value={current[1]}
        onChange={(next) => update(1, next)}
        style={{ width: "50%" }}
      />
    </Space.Compact>
  );
}

export default function StrategyPage() {
  const [form] = Form.useForm();
  const navigate = useNavigate();
  const [strategies, setStrategies] = useState([]);
  const [currentId, setCurrentId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [status, setStatus] = useState("draft");
  const [jsonText, setJsonText] = useState(() => JSON.stringify(defaultConfig(), null, 2));
  const [jsonError, setJsonError] = useState(null);
  const [saveErrors, setSaveErrors] = useState(null);
  const [saving, setSaving] = useState(false);
  const [factors, setFactors] = useState([]);
  const [industries, setIndustries] = useState([]);
  const [cloneOpen, setCloneOpen] = useState(false);
  const [cloneId, setCloneId] = useState(null);
  const [cloneName, setCloneName] = useState("");
  const [cloning, setCloning] = useState(false);
  const [statusFilter, setStatusFilter] = useState("all");
  const [listLoading, setListLoading] = useState(false);
  const [rowActionId, setRowActionId] = useState(null);
  const [editorOpen, setEditorOpen] = useState(false);

  const factorsValue = Form.useWatch("factors", form) || [];
  const industryExcludeValue = Form.useWatch(["filters", "industry_exclude"], form) || [];
  const industryIncludeValue = Form.useWatch(["filters", "industry_include"], form) || [];
  const industryOptions = useMemo(
    () => strategyIndustryOptions(industries, industryExcludeValue, industryIncludeValue),
    [industries, industryExcludeValue, industryIncludeValue]
  );
  const weightTotal = useMemo(
    () => factorsValue.reduce((total, item) => total + (Number(item?.weight) || 0), 0),
    [factorsValue]
  );

  const loadStrategies = async () => {
    setListLoading(true);
    try {
      const rows = await api.get("/api/strategies");
      setStrategies(rows);
      return rows;
    } finally {
      setListLoading(false);
    }
  };

  const refreshStrategies = async () => {
    try {
      await loadStrategies();
    } catch (error) {
      message.error(`刷新策略列表失败：${errorText(error)}`);
    }
  };

  useEffect(() => {
    Promise.all([loadStrategies(), api.get("/api/factors")])
      .then(([, factorRows]) => {
        setFactors(factorRows);
      })
      .catch((error) => message.error(`初始化失败：${errorText(error)}`));
    api.get("/api/industries")
      .then(setIndustries)
      .catch((error) => message.warning(`行业列表加载失败：${errorText(error)}`));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const applyConfig = (config) => {
    form.setFieldsValue(formValuesFromConfig(config));
    setJsonText(JSON.stringify(config, null, 2));
    setJsonError(null);
  };

  const selectStrategy = async (strategyId) => {
    try {
      const data = await api.get(`/api/strategies/${strategyId}`);
      setCurrentId(strategyId);
      setDetail(data);
      setStatus(data.status);
      setSaveErrors(null);
      applyConfig(data.config);
      setEditorOpen(true);
    } catch (error) {
      message.error(`加载策略失败：${errorText(error)}`);
    }
  };

  const handleFormChange = (_changed, allValues) => {
    try {
      const config = configFromForm(allValues);
      setJsonText(JSON.stringify(config, null, 2));
    } catch {
      /* 表单中间态可能缺少日期，保持上一次 JSON */
    }
  };

  const handleJsonChange = (event) => {
    const text = event.target.value;
    setJsonText(text);
    if (!text.trim()) {
      setJsonError("JSON 不能为空");
      return;
    }
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch (error) {
      setJsonError(`JSON 解析失败：${error.message}`);
      return;
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      setJsonError("JSON 顶层必须是对象");
      return;
    }
    setJsonError(null);
    form.setFieldsValue(formValuesFromConfig(parsed));
  };

  const createNew = () => {
    const config = defaultConfig();
    if (factors.length > 0) {
      const picked = factors.slice(0, Math.min(3, factors.length));
      const weight = Number((1 / picked.length).toFixed(6));
      config.factors = picked.map((factor, index) => ({
        name: factor.name,
        weight: index === picked.length - 1 ? Number((1 - weight * (picked.length - 1)).toFixed(6)) : weight,
        pre: [],
      }));
    }
    setCurrentId(null);
    setDetail(null);
    setStatus("draft");
    setSaveErrors(null);
    applyConfig(config);
    setEditorOpen(true);
  };

  const closeEditor = () => {
    setEditorOpen(false);
    setCurrentId(null);
    setDetail(null);
    setStatus("draft");
    setSaveErrors(null);
    form.resetFields();
    applyConfig(defaultConfig());
  };

  const buildPayload = () => {
    try {
      return JSON.parse(jsonText);
    } catch (error) {
      setSaveErrors([`JSON 解析失败：${error.message}`]);
      return null;
    }
  };

  const handleSave = async () => {
    const payload = buildPayload();
    if (!payload) {
      return;
    }
    setSaving(true);
    setSaveErrors(null);
    try {
      if (currentId) {
        const saved = await api.post(
          `/api/strategies/${currentId}/save`,
          payload,
          { status }
        );
        message.success(`已保存 ${saved.name} v${saved.version}`);
      } else {
        const saved = await api.post("/api/strategies", payload, { status });
        message.success(`已创建 ${saved.name} v${saved.version}`);
      }
      closeEditor();
      await refreshStrategies();
    } catch (error) {
      if (error instanceof Error && Array.isArray(error.payload?.detail)) {
        setSaveErrors(error.payload.detail);
      } else {
        setSaveErrors([errorText(error)]);
      }
      message.error(`保存失败：${errorText(error)}`);
    } finally {
      setSaving(false);
    }
  };

  const openClone = (row) => {
    const strategyId = row?.strategy_id ?? currentId;
    if (!strategyId) {
      return;
    }
    setCloneId(strategyId);
    setCloneName(`${row?.name ?? detail?.name ?? "策略"}-副本`);
    setCloneOpen(true);
  };

  const handleClone = async () => {
    if (!cloneId || !cloneName.trim()) {
      return;
    }
    setCloning(true);
    try {
      const cloned = await api.post(`/api/strategies/${cloneId}/clone`, {
        name: cloneName.trim(),
        status: "draft",
      });
      message.success(`已克隆为 ${cloned.name} v${cloned.version}`);
      setCloneOpen(false);
      setCloneId(null);
      setCloneName("");
      await refreshStrategies();
      await selectStrategy(cloned.strategy_id);
    } catch (error) {
      message.error(`克隆失败：${errorText(error)}`);
    } finally {
      setCloning(false);
    }
  };

  const handleRowStatus = async (row) => {
    const nextStatus = row.status === "active" ? "retired" : "active";
    const request = strategyStatusRequest(row.strategy_id, nextStatus);
    setRowActionId(row.strategy_id);
    try {
      const updated = await api.patch(request.path, request.body);
      if (currentId === row.strategy_id) {
        setDetail(updated);
        setStatus(updated.status);
      }
      await loadStrategies();
      message.success(
        `${updated.name} v${updated.version}已${nextStatus === "active" ? "激活" : "停用"}`
      );
    } catch (error) {
      message.error(`状态更新失败：${errorText(error)}`);
    } finally {
      setRowActionId(null);
    }
  };

  const handleDelete = async (row) => {
    setRowActionId(row.strategy_id);
    try {
      await api.del(strategyDeleteUrl(row.strategy_id));
      message.success(`已删除 ${row.name} v${row.version}`);
      if (currentId === row.strategy_id) {
        closeEditor();
      }
      await refreshStrategies();
    } catch (error) {
      message.error(`删除失败：${errorText(error)}`);
    } finally {
      setRowActionId(null);
    }
  };

  const filteredStrategies = useMemo(
    () => strategies.filter((row) => {
      if (statusFilter === "all") {
        return true;
      }
      if (statusFilter === "inactive") {
        return row.status !== "active";
      }
      return row.status === statusFilter;
    }),
    [statusFilter, strategies]
  );

  const factorOptions = strategyFactorOptions(factors);

  return (
    <div className="page-stack">
      <Card
        title="策略配置列表"
        extra={
          <Space wrap>
            <Select
              value={statusFilter}
              onChange={setStatusFilter}
              style={{ width: 120 }}
              options={[
                { value: "all", label: "全部状态" },
                { value: "active", label: "已激活" },
                { value: "inactive", label: "未激活" },
              ]}
            />
            <Button onClick={refreshStrategies} loading={listLoading}>刷新</Button>
            <Button type="primary" onClick={createNew}>新增策略配置</Button>
          </Space>
        }
      >
        <Table
          rowKey="strategy_id"
          loading={listLoading}
          dataSource={filteredStrategies}
          scroll={{ x: 1180 }}
          pagination={{ pageSize: 10, showTotal: (total) => `共 ${total} 个版本` }}
          locale={{ emptyText: <Empty description="暂无符合条件的策略配置" /> }}
          columns={[
            { title: "策略名", dataIndex: "name", width: 180, fixed: "left" },
            { title: "版本", dataIndex: "version", width: 80, render: (value) => `v${value}` },
            {
              title: "状态",
              dataIndex: "status",
              width: 160,
              render: (value) => (
                <Tag color={STATUS_COLORS[value] || "default"}>{strategyStatusLabel(value)}</Tag>
              ),
            },
            {
              title: "配置哈希",
              dataIndex: "config_hash",
              width: 150,
              render: (value) => value?.slice(0, 12) || "-",
            },
            {
              title: "操作",
              key: "actions",
              width: 570,
              fixed: "right",
              render: (_, row) => (
                <Space size={0} wrap>
                  <Button type="link" size="small" onClick={() => selectStrategy(row.strategy_id)}>
                    编辑/查看
                  </Button>
                  <Button type="link" size="small" onClick={() => openClone(row)}>克隆</Button>
                  <Button
                    type="link"
                    size="small"
                    onClick={() => navigate(`/backtest?strategy=${row.strategy_id}`)}
                  >
                    回测
                  </Button>
                  <LineageModal strategyId={row.strategy_id} />
                  <Popconfirm
                    title={row.status === "active" ? "确认停用该策略版本？" : "确认激活该策略版本？"}
                    description={row.status === "active" ? "停用不会删除历史数据。" : "激活前将执行策略可满足性检查。"}
                    onConfirm={() => handleRowStatus(row)}
                    okButtonProps={{ loading: rowActionId === row.strategy_id }}
                  >
                    <Button type="link" size="small">
                      {row.status === "active" ? "停用" : "激活"}
                    </Button>
                  </Popconfirm>
                  <Popconfirm
                    title="确认删除该策略版本？"
                    description="仅删除当前版本；存在任务或研究历史引用时将被拒绝。"
                    onConfirm={() => handleDelete(row)}
                    okButtonProps={{ danger: true, loading: rowActionId === row.strategy_id }}
                    okText="删除"
                  >
                    <Button type="link" size="small" danger>删除</Button>
                  </Popconfirm>
                </Space>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title={detail ? `策略配置 · ${detail.name} v${detail.version}` : "新增策略配置"}
        open={editorOpen}
        onCancel={closeEditor}
        footer={null}
        width={1400}
        maskClosable={!saving}
        closable={!saving}
        keyboard={!saving}
      >
        <div className="page-stack">
      <Card>
        <div className="toolbar">
          <Select
            style={{ minWidth: 320 }}
            placeholder="选择策略"
            value={currentId ?? undefined}
            onChange={selectStrategy}
            options={strategies.map((row) => ({
              value: row.strategy_id,
              label: `${row.name} v${row.version} · ${row.status}`,
            }))}
            notFoundContent={<Empty description="尚无策略" />}
          />
          <Space wrap>
            <Button onClick={createNew}>新建</Button>
            <Button
              onClick={() => openClone()}
              disabled={!currentId}
            >
              克隆
            </Button>
            <Select value={status} onChange={setStatus} options={STATUS_OPTIONS} />
            <Button type="primary" onClick={handleSave} loading={saving}>
              {currentId ? "保存新版本" : "创建策略"}
            </Button>
            <Button
              disabled={!currentId}
              onClick={() => navigate(`/backtest?strategy=${currentId}`)}
            >
              去回测
            </Button>
            <LineageModal strategyId={currentId} />
          </Space>
          {detail ? (
            <Space wrap>
              <Tag color={STATUS_COLORS[detail.status] || "default"}>{detail.status}</Tag>
              <Typography.Text type="secondary">
                v{detail.version} · {detail.config_hash?.slice(0, 12)}
              </Typography.Text>
            </Space>
          ) : (
            <Tag color="default">未保存</Tag>
          )}
        </div>
      </Card>

      {saveErrors?.length ? (
        <Alert
          type="error"
          showIcon
          message="API 校验未通过"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {saveErrors.map((item, index) => (
                <li key={`${item}-${index}`}>{item}</li>
              ))}
            </ul>
          }
        />
      ) : null}

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={14}>
          <Card title="配置表单">
            <Form
              form={form}
              layout="vertical"
              onValuesChange={handleFormChange}
              initialValues={formValuesFromConfig(defaultConfig())}
            >
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item
                    name="name"
                    label="策略名"
                    rules={[{ required: true, message: "请输入策略名" }]}
                    extra="已保存策略不可改名（保存时后端会拒绝）"
                  >
                    <Input maxLength={64} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name="universe"
                    label="股票池"
                    rules={[{ required: true, message: "请输入股票池" }]}
                  >
                    <Input />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">
                <Space size={6}>
                  <span>因子权重与预处理</span>
                  <Tooltip title={PREPROCESS_HELP} placement="topLeft">
                    <QuestionCircleOutlined aria-label="预处理流水线说明" style={{ color: "#1677ff", cursor: "help" }} />
                  </Tooltip>
                </Space>
              </Divider>
              <Form.List name="factors">
                {(fields, { add, remove }) => (
                  <div className="page-stack">
                    {fields.map((field) => (
                      <Row key={field.key} gutter={8} align="middle" style={{ width: "100%" }}>
                        <Col flex="1 1 200px">
                          <Form.Item
                            name={[field.name, "name"]}
                            rules={[{ required: true, message: "选择因子" }]}
                            style={{ marginBottom: 8 }}
                          >
                            <Select
                              showSearch
                              placeholder="选择因子（中英文搜索）"
                              options={factorOptions}
                              filterOption={strategyFactorFilterOption}
                            />
                          </Form.Item>
                        </Col>
                        <Col flex="0 0 120px">
                          <Form.Item
                            name={[field.name, "weight"]}
                            rules={[{ required: true, message: "权重" }]}
                            style={{ marginBottom: 8 }}
                          >
                            <InputNumber
                              min={0.0001}
                              max={1}
                              step={0.05}
                              style={{ width: "100%" }}
                            />
                          </Form.Item>
                        </Col>
                        <Col flex="1 1 200px">
                          <Form.Item name={[field.name, "pre"]} style={{ marginBottom: 8 }}>
                            <Select
                              mode="multiple"
                              allowClear
                              placeholder="预处理流水线"
                              options={PREPROCESS_OPTIONS}
                            />
                          </Form.Item>
                        </Col>
                        <Col flex="0 0 40px">
                          <Button danger type="text" onClick={() => remove(field.name)}>
                            删
                          </Button>
                        </Col>
                      </Row>
                    ))}
                    <Space wrap>
                      <Button onClick={() => add({ name: undefined, weight: 0.1, pre: [] })}>
                        + 因子
                      </Button>
                      <Tag color={Math.abs(weightTotal - 1) <= 1e-6 ? "success" : "error"}>
                        权重合计 {weightTotal.toFixed(6)}
                      </Tag>
                    </Space>
                  </div>
                )}
              </Form.List>

              <Divider orientation="left">股票池过滤</Divider>
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item name={["filters", "board"]} label="板块（空 = 不限）">
                    <Select mode="multiple" allowClear options={BOARD_OPTIONS} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "mktcap"]}
                    label="流通市值区间（亿元）"
                  >
                    <MktcapRange />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["filters", "st"]}
                    label="允许 ST"
                    valuePropName="checked"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["filters", "suspend"]}
                    label="允许停牌"
                    valuePropName="checked"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item
                    name={["filters", "limit"]}
                    label="允许涨跌停"
                    valuePropName="checked"
                  >
                    <Switch />
                  </Form.Item>
                </Col>
                <Col xs={12} md={6}>
                  <Form.Item name={["filters", "roe_min"]} label="ROE 下限">
                    <InputNumber style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "industry_exclude"]}
                    label="排除行业"
                  >
                    <Select
                      mode="multiple"
                      showSearch
                      optionFilterProp="label"
                      options={industryOptions}
                      placeholder="请选择或搜索行业"
                    />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "industry_include"]}
                    label="仅限行业（空 = 不限）"
                  >
                    <Select
                      mode="multiple"
                      showSearch
                      optionFilterProp="label"
                      options={industryOptions}
                      placeholder="请选择或搜索行业"
                    />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "debt_ratio_max"]}
                    label="负债率上限"
                  >
                    <InputNumber style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">选股与组合</Divider>
              <Row gutter={16}>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "top_n"]} label="TopN">
                    <InputNumber min={1} max={500} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "max_weight"]} label="单票权重上限">
                    <InputNumber min={0.0001} max={1} step={0.05} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "turnover_cap"]} label="换手上限">
                    <InputNumber min={0} max={1} step={0.05} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "weighting"]} label="权重方式">
                    <Select options={WEIGHTING_OPTIONS} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["selection", "ic_lookback_days"]} label="IC 回看天数">
                    <InputNumber min={5} max={504} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>

              <Divider orientation="left">回测参数</Divider>
              <Row gutter={16}>
                <Col xs={24} md={12}>
                  <Form.Item name={["backtest", "start"]} label="开始日">
                    <DatePicker style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item name={["backtest", "end"]} label="结束日">
                    <DatePicker style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item
                    name={["backtest", "benchmark"]}
                    label="基准"
                    rules={[{ required: true, message: "请输入基准代码" }]}
                  >
                    <Input placeholder="000300.SH" />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "deal"]} label="成交价">
                    <Select options={DEAL_OPTIONS} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "fee"]} label="佣金">
                    <InputNumber min={0} max={0.01} step={0.0001} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "stamp"]} label="印花税">
                    <InputNumber min={0} max={0.01} step={0.0001} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "slippage"]} label="滑点">
                    <InputNumber min={0} max={0.1} step={0.0005} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "participation_cap"]} label="成交占比上限">
                    <InputNumber min={0} max={1} step={0.01} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
                <Col xs={12} md={8}>
                  <Form.Item name={["backtest", "initial_cash"]} label="初始资金">
                    <InputNumber min={1} step={10000} style={{ width: "100%" }} />
                  </Form.Item>
                </Col>
              </Row>
            </Form>
          </Card>
        </Col>

        <Col xs={24} xl={10}>
          <Card
            title="JSON 配置"
            extra={
              <Typography.Text type={jsonError ? "danger" : "secondary"}>
                {jsonError || "表单 ⇄ JSON 实时同步"}
              </Typography.Text>
            }
          >
            <Input.TextArea
              className="json-editor"
              value={jsonText}
              onChange={handleJsonChange}
              spellCheck={false}
              autoSize={{ minRows: 28, maxRows: 44 }}
            />
          </Card>
          {detail?.lineage ? (
            <Card title="血缘" style={{ marginTop: 16 }}>
              <pre className="json-preview">{JSON.stringify(detail.lineage, null, 2)}</pre>
            </Card>
          ) : null}
        </Col>
      </Row>
        </div>
      </Modal>

      <Modal
        title="克隆策略"
        open={cloneOpen}
        onCancel={() => {
          setCloneOpen(false);
          setCloneId(null);
        }}
        onOk={handleClone}
        confirmLoading={cloning}
        okText="克隆"
        okButtonProps={{ disabled: !cloneName.trim() }}
      >
        <Typography.Paragraph type="secondary">
          克隆会生成同一配置的新策略草稿，原策略保持不变。
        </Typography.Paragraph>
        <Input
          value={cloneName}
          onChange={(event) => setCloneName(event.target.value)}
          maxLength={64}
          placeholder="新策略名"
        />
      </Modal>
    </div>
  );
}
