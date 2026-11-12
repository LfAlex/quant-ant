import { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Card,
  Col,
  DatePicker,
  Descriptions,
  Empty,
  List,
  Row,
  Select,
  Space,
  Spin,
  Statistic,
  Tag,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";

const CONCLUSION_COLORS = { 关注: "success", 观望: "default", 回避: "error" };
const TREND_COLORS = { 多头: "red", 震荡: "blue", 空头: "green", 未知: "default" };
const SEVERITY_COLORS = { high: "error", medium: "warning", low: "default" };

function num(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "未提供";
  }
  return Number(value).toFixed(digits);
}

function pct(value, digits = 1) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "未提供";
  }
  return `${Number(value).toFixed(digits)}%`;
}

function sourceRefs(refs) {
  if (!refs || refs.length === 0) {
    return null;
  }
  return (
    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
      {refs.join(" · ")}
    </Typography.Text>
  );
}

function CardBlock({ card }) {
  const levels = card.levels || {};
  const evidence = card.evidence || {};
  return (
    <Card
      size="small"
      title={
        <Space wrap>
          <Tag color={CONCLUSION_COLORS[card.conclusion] || "default"}>{card.conclusion}</Tag>
          <Typography.Text strong>{card.symbol}</Typography.Text>
          <Typography.Text>{card.name || "未提供"}</Typography.Text>
          <Tag>{card.board || "未提供"}</Tag>
          <Tag color={TREND_COLORS[card.trend] || "default"}>{card.trend}</Tag>
          {card.strategy_name ? (
            <Tag color="blue">
              {card.strategy_name} v{card.strategy_version}
            </Tag>
          ) : null}
        </Space>
      }
      extra={<Typography.Text type="secondary">第 {card.rank} 名</Typography.Text>}
    >
      <Row gutter={[12, 8]}>
        <Col xs={12} md={6}>
          <Statistic title="评分分位" value={pct(card.score_percentile)} />
        </Col>
        <Col xs={12} md={6}>
          <Statistic title="评分" value={num(card.score, 4)} />
        </Col>
        <Col xs={12} md={6}>
          <Statistic title="权重" value={card.weight === null ? "未提供" : pct(card.weight * 100, 2)} />
        </Col>
        <Col xs={12} md={6}>
          <Statistic title="收盘" value={num(card.close)} />
        </Col>
      </Row>
      <Descriptions size="small" column={{ xs: 1, md: 3 }} style={{ marginTop: 12 }}>
        <Descriptions.Item label="入场">{num(levels.entry)}</Descriptions.Item>
        <Descriptions.Item label="止损">{num(levels.stop)}</Descriptions.Item>
        <Descriptions.Item label="目标">{num(levels.target)}</Descriptions.Item>
      </Descriptions>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {levels.basis || "未提供价位依据"}
      </Typography.Text>

      <Space direction="vertical" size={6} style={{ marginTop: 12, width: "100%" }}>
        <div>
          <Typography.Text strong>风险</Typography.Text>
          <div className="tag-list" style={{ marginTop: 4 }}>
            {(card.risks || []).length === 0 ? (
              <Typography.Text type="secondary">无库内风险证据</Typography.Text>
            ) : (
              card.risks.map((item) => (
                <Tag key={`${item.code}-${item.text}`} color={SEVERITY_COLORS[item.severity] || "default"}>
                  {item.text}
                </Tag>
              ))
            )}
          </div>
        </div>
        <div>
          <Typography.Text strong>催化</Typography.Text>
          <div className="tag-list" style={{ marginTop: 4 }}>
            {(card.catalysts || []).length === 0 ? (
              <Typography.Text type="secondary">无库内催化证据</Typography.Text>
            ) : (
              card.catalysts.map((item) => (
                <Tag key={`${item.code}-${item.text}`} color="gold">
                  {item.text}
                </Tag>
              ))
            )}
          </div>
        </div>
        <div>
          <Typography.Text strong>操作检查清单</Typography.Text>
          <List
            size="small"
            dataSource={card.checklist || []}
            renderItem={(item) => <List.Item>{item}</List.Item>}
          />
        </div>
        <div>
          <Typography.Text strong>证据</Typography.Text>
          <Descriptions size="small" column={1} style={{ marginTop: 4 }}>
            <Descriptions.Item label="因子分位">
              {Object.keys(evidence.factor_percentiles || {}).length === 0
                ? "未提供"
                : Object.entries(evidence.factor_percentiles)
                    .map(([name, value]) => `${name} ${pct(value)}`)
                    .join(" · ")}
            </Descriptions.Item>
            <Descriptions.Item label="事件">
              {(evidence.events || []).length === 0
                ? "未提供"
                : evidence.events.map((item) => `${item.event_type}@${item.ex_date}`).join(" · ")}
            </Descriptions.Item>
            <Descriptions.Item label="事后胜率">
              {evidence.hit_stats?.hit_summary ? "已回填" : "未提供"}
            </Descriptions.Item>
          </Descriptions>
          {sourceRefs(card.source_refs)}
        </div>
        {(card.missing || []).length > 0 ? (
          <div>
            <Typography.Text strong>缺失输入</Typography.Text>
            <div className="tag-list" style={{ marginTop: 4 }}>
              {card.missing.map((item) => (
                <Tag color="default" key={item}>
                  {item}
                </Tag>
              ))}
            </div>
          </div>
        ) : null}
        {(card.degraded_reasons || []).length > 0 ? (
          <Alert
            type="warning"
            showIcon
            message={`数据降级：${card.degraded_reasons.join("、")}`}
          />
        ) : null}
      </Space>
    </Card>
  );
}

export default function DecisionPage() {
  const [searchParams] = useSearchParams();
  const dateParam = searchParams.get("date");
  const [tradeDate, setTradeDate] = useState(() => (dateParam ? dayjs(dateParam) : dayjs()));
  const [payload, setPayload] = useState(null);
  const [history, setHistory] = useState([]);
  const [loading, setLoading] = useState(false);
  const [notFound, setNotFound] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api
      .get("/api/reports/decision/history", { limit: 30 })
      .then((rows) => {
        if (!cancelled) {
          setHistory(rows || []);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setHistory([]);
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const load = useCallback((date) => {
    if (!date) {
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setNotFound(false);
    api
      .get(`/api/reports/decision/${date.format("YYYY-MM-DD")}`)
      .then((data) => {
        if (!cancelled) {
          setPayload(data);
        }
      })
      .catch((error) => {
        if (!cancelled) {
          if (error?.status === 404) {
            setPayload(null);
            setNotFound(true);
          } else {
            message.error(`加载决策仪表盘失败：${errorText(error)}`);
            setPayload(null);
          }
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
  }, []);

  useEffect(() => load(tradeDate), [load, tradeDate]);

  const overview = payload?.market?.overview || {};
  const breadth = overview.breadth || {};
  const limitStats = overview.limit_stats || {};
  const sentiment = overview.sentiment || {};
  const gates = payload?.data_quality?.gates || [];
  const failedGates = gates.filter((gate) => gate.status !== "pass");

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Space wrap>
        <Typography.Title level={4} style={{ margin: 0 }}>
          决策仪表盘
        </Typography.Title>
        <DatePicker
          value={tradeDate}
          onChange={(value) => setTradeDate(value || dayjs())}
          allowClear={false}
        />
        <Select
          style={{ minWidth: 180 }}
          placeholder="历史仪表盘"
          value={null}
          options={history.map((item) => ({
            value: item.trade_date,
            label: `${item.trade_date}（${item.cards} 只 / 降级 ${item.degraded}）`,
          }))}
          onChange={(value) => value && setTradeDate(dayjs(value))}
        />
      </Space>

      {failedGates.length > 0 ? (
        <Alert
          type={failedGates.some((gate) => gate.status === "fail") ? "error" : "warning"}
          showIcon
          message="数据质量门禁"
          description={
            <Space direction="vertical" size={2}>
              {failedGates.map((gate) => (
                <span key={gate.name}>
                  {gate.name}: {gate.status}
                </span>
              ))}
            </Space>
          }
        />
      ) : null}

      <Spin spinning={loading}>
        {notFound ? (
          <Empty description="该交易日没有决策仪表盘（先跑日终链路 decision 步）" />
        ) : !payload ? (
          <Empty description="暂无数据" />
        ) : (
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Card size="small" title={`市场氛围 ${payload.trade_date}`}>
              <Row gutter={[16, 16]}>
                <Col xs={12} md={4}>
                  <Statistic title="上涨" value={breadth.up ?? "未提供"} />
                </Col>
                <Col xs={12} md={4}>
                  <Statistic title="下跌" value={breadth.down ?? "未提供"} />
                </Col>
                <Col xs={12} md={4}>
                  <Statistic title="涨停" value={limitStats.limit_up ?? "未提供"} />
                </Col>
                <Col xs={12} md={4}>
                  <Statistic title="炸板" value={limitStats.limit_break ?? "未提供"} />
                </Col>
                <Col xs={12} md={4}>
                  <Statistic title="最高连板" value={limitStats.max_boards ?? "未提供"} />
                </Col>
                <Col xs={12} md={4}>
                  <Statistic
                    title="情绪阶段"
                    value={sentiment.stage || "未提供"}
                    valueStyle={{ fontSize: 18 }}
                  />
                </Col>
              </Row>
            </Card>

            {(payload.cards || []).length === 0 ? (
              <Empty description="无信号日：仪表盘已生成，cards=[]" />
            ) : (
              <Space direction="vertical" size={12} style={{ width: "100%" }}>
                {payload.cards.map((card) => (
                  <CardBlock key={`${card.strategy_id}-${card.symbol}`} card={card} />
                ))}
              </Space>
            )}
          </Space>
        )}
      </Spin>
    </Space>
  );
}
