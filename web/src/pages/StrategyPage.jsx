import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  AutoComplete,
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
  Row,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";
import LineageModal from "../components/LineageModal.jsx";

const STATUS_OPTIONS = [
  { value: "draft", label: "draft（草稿）" },
  { value: "active", label: "active（生效）" },
  { value: "retired", label: "retired（退役）" },
];

const STATUS_COLORS = { draft: "default", active: "success", retired: "warning" };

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

const PREPROCESS_OPTIONS = [
  "winsorize",
  "zscore",
  "negate",
  "fill_nan_median",
  "neutralize_industry",
  "neutralize_size",
].map((value) => ({ value, label: value }));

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

function configFromForm(values) {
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
  const [cloneOpen, setCloneOpen] = useState(false);
  const [cloneName, setCloneName] = useState("");
  const [cloning, setCloning] = useState(false);

  const factorsValue = Form.useWatch("factors", form) || [];
  const weightTotal = useMemo(
    () => factorsValue.reduce((total, item) => total + (Number(item?.weight) || 0), 0),
    [factorsValue]
  );

  const loadStrategies = async (selectId) => {
    const rows = await api.get("/api/strategies");
    setStrategies(rows);
    return rows;
  };

  useEffect(() => {
    Promise.all([loadStrategies(), api.get("/api/factors")])
      .then(([rows, factorRows]) => {
        setFactors(factorRows);
        const preferred = rows.find((row) => row.status === "active") || rows[0];
        if (preferred) {
          selectStrategy(preferred.strategy_id);
        }
      })
      .catch((error) => message.error(`初始化失败：${errorText(error)}`));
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
        setDetail(saved);
        setStatus(saved.status);
        applyConfig(saved.config);
        message.success(`已保存 ${saved.name} v${saved.version}`);
      } else {
        const saved = await api.post("/api/strategies", payload, { status });
        message.success(`已创建 ${saved.name} v${saved.version}`);
        await loadStrategies();
        await selectStrategy(saved.strategy_id);
      }
      await loadStrategies();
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

  const handleClone = async () => {
    if (!currentId || !cloneName.trim()) {
      return;
    }
    setCloning(true);
    try {
      const cloned = await api.post(`/api/strategies/${currentId}/clone`, {
        name: cloneName.trim(),
        status: "draft",
      });
      message.success(`已克隆为 ${cloned.name} v${cloned.version}`);
      setCloneOpen(false);
      setCloneName("");
      await loadStrategies();
      await selectStrategy(cloned.strategy_id);
    } catch (error) {
      message.error(`克隆失败：${errorText(error)}`);
    } finally {
      setCloning(false);
    }
  };

  const factorOptions = factors.map((factor) => ({
    value: factor.name,
    label: `${factor.name} · ${factor.category}`,
  }));

  return (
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
              onClick={() => {
                setCloneName(currentId ? `${detail?.name || "策略"}-副本` : "");
                setCloneOpen(true);
              }}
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

              <Divider orientation="left">因子权重</Divider>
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
                            <AutoComplete
                              placeholder="因子名（可从库中选择或输入）"
                              options={factorOptions}
                              filterOption={(input, option) =>
                                String(option?.label ?? option?.value ?? "")
                                  .toLowerCase()
                                  .includes(input.toLowerCase())
                              }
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
                    <Select mode="tags" placeholder="输入行业名后回车" />
                  </Form.Item>
                </Col>
                <Col xs={24} md={12}>
                  <Form.Item
                    name={["filters", "industry_include"]}
                    label="仅限行业（空 = 不限）"
                  >
                    <Select mode="tags" placeholder="输入行业名后回车" />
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

      <Modal
        title="克隆策略"
        open={cloneOpen}
        onCancel={() => setCloneOpen(false)}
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
