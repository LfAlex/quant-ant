import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Card,
  Col,
  Descriptions,
  Empty,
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

export default function FactorsPage() {
  const [factors, setFactors] = useState([]);
  const [factorId, setFactorId] = useState(null);
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    api
      .get("/api/factors")
      .then((rows) => {
        setFactors(rows);
        if (rows.length > 0) {
          setFactorId(rows[0].factor_id);
        }
      })
      .catch((error) => message.error(`加载因子库失败：${errorText(error)}`));
  }, []);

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
      <Card>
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
              label: `${row.name} · ${row.category} · v${row.version}（${row.status}）`,
            }))}
            notFoundContent={<Empty description="因子库为空，请先注册因子" />}
          />
          {factor ? (
            <Space wrap>
              <Tag color="blue">{factor.category}</Tag>
              <Typography.Text type="secondary">{factor.func_name}</Typography.Text>
            </Space>
          ) : null}
        </div>
      </Card>

      {factors.length === 0 ? (
        <Alert
          type="info"
          showIcon
          message="因子库为空"
          description="运行因子注册/日终链路后，这里会显示 IC、分层、衰减与滚动诊断。"
        />
      ) : null}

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

      <Row gutter={[16, 16]}>
        <Col xs={24} xl={12}>
          <Card title="十分组分层收益">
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
              <Empty description="尚无参数高原分析（票 21 / 诊断脚本生成）" />
            )}
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="复核提示">
            {payload?.review_flags?.length ? (
              <Table
                size="small"
                rowKey="review_date"
                pagination={{ pageSize: 8 }}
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
            <Descriptions.Item label="名称">{factor.name}</Descriptions.Item>
            <Descriptions.Item label="版本">v{factor.version}</Descriptions.Item>
            <Descriptions.Item label="预处理">
              {(factor.preprocess || []).length ? factor.preprocess.join(" → ") : "无"}
            </Descriptions.Item>
            <Descriptions.Item label="参数" span={2}>
              <code>{JSON.stringify(factor.params || {})}</code>
            </Descriptions.Item>
          </Descriptions>
        </Card>
      ) : null}
    </div>
  );
}
