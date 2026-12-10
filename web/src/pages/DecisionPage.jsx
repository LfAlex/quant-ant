import { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Col,
  Collapse,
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
import { DislikeOutlined, LikeOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { api, errorText, llmFeedbackCreate, llmFeedbackDelete } from "../api.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";
import StockLink from "../components/StockLink.jsx";

const CONCLUSION_COLORS = { 关注: "success", 观望: "default", 回避: "error" };
const TREND_COLORS = { 多头: "red", 震荡: "blue", 空头: "green", 未知: "default" };
const SEVERITY_COLORS = { high: "error", medium: "warning", low: "default" };
const VERDICT_COLORS = {
  pass: "success",
  mismatch: "error",
  not_found: "warning",
  unsupported: "default",
};
const OUTCOME_COLORS = { hit: "success", miss: "error", flat: "default", unavailable: "default" };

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

function EvidenceIds({ ids }) {
  if (!ids || ids.length === 0) {
    return null;
  }
  return (
    <Typography.Text type="secondary" style={{ fontSize: 12 }}>
      {ids.join(" · ")}
    </Typography.Text>
  );
}

function AiAnalysisBlock({ llm }) {
  const [feedback, setFeedback] = useState(llm?.feedback || null);
  const [savingFeedback, setSavingFeedback] = useState(false);

  useEffect(() => {
    setFeedback(llm?.feedback || null);
  }, [llm]);

  const submitFeedback = async (verdict) => {
    if (!llm?.analysis_id) {
      return;
    }
    setSavingFeedback(true);
    try {
      const item = await llmFeedbackCreate(llm.analysis_id, { verdict });
      setFeedback(item);
      message.success(verdict === "useful" ? "已标记有用" : "已标记没用");
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setSavingFeedback(false);
    }
  };

  const clearFeedback = async () => {
    if (!llm?.analysis_id) {
      return;
    }
    setSavingFeedback(true);
    try {
      await llmFeedbackDelete(llm.analysis_id);
      setFeedback(null);
      message.success("已撤销反馈");
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setSavingFeedback(false);
    }
  };

  const label = (
    <Space wrap>
      <Typography.Text strong>AI 分析（可审计）</Typography.Text>
      <Tag color={llm ? (llm.status === "ok" ? "blue" : "warning") : "default"}>
        {llm ? llm.status : "未生成"}
      </Tag>
      {llm?.cached ? <Tag>缓存</Tag> : null}
    </Space>
  );

  if (!llm) {
    return (
      <Collapse
        size="small"
        style={{ marginTop: 12 }}
        items={[
          {
            key: "ai",
            label,
            children: (
              <Typography.Text type="secondary">
                该交易日未生成 AI 分析（默认关闭或不在前 N 只）。核心策略结论以上方确定性卡为准。
              </Typography.Text>
            ),
          },
        ]}
      />
    );
  }

  const body = llm.conclusion || {};
  const claims = llm.claims || [];
  const checks = llm.checks || {};
  const claimChecks = checks.claims || [];
  const outcomes = checks.outcomes || [];
  const claimKey = (path, value) => `${path}|${JSON.stringify(value)}`;
  const byClaim = Object.fromEntries(
    claimChecks.map((item) => [claimKey(item.claim_path, item.expected), item]),
  );

  if (llm.status !== "ok") {
    return (
      <Collapse
        size="small"
        style={{ marginTop: 12 }}
        items={[
          {
            key: "ai",
            label,
            children: (
              <Alert
                type="warning"
                showIcon
                message={`AI 分析不可用：${llm.status}`}
                description={llm.error || "已降级为上方确定性卡，未进入信号路径。"}
              />
            ),
          },
        ]}
      />
    );
  }

  const levels = body.levels || {};
  return (
    <Collapse
      size="small"
      style={{ marginTop: 12 }}
      items={[
        {
          key: "ai",
          label,
          children: (
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              <Typography.Paragraph style={{ marginBottom: 0 }}>
                {body.thesis || "未提供论据"}
              </Typography.Paragraph>
              <Space wrap>
                <Tag color={CONCLUSION_COLORS[body.conclusion] || "default"}>
                  {body.conclusion || "未提供"}
                </Tag>
                <Tag>置信度 {body.confidence || "未提供"}</Tag>
                <Tag color={TREND_COLORS[body.trend] || "default"}>{body.trend || "未提供"}</Tag>
                <Tag>入场 {num(levels.entry)}</Tag>
                <Tag>止损 {num(levels.stop)}</Tag>
                <Tag>目标 {num(levels.target)}</Tag>
              </Space>
              <Space wrap size={8}>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  人工抽检
                </Typography.Text>
                <Button
                  size="small"
                  icon={<LikeOutlined />}
                  type={feedback?.verdict === "useful" ? "primary" : "default"}
                  loading={savingFeedback}
                  onClick={() => submitFeedback("useful")}
                >
                  有用
                </Button>
                <Button
                  size="small"
                  icon={<DislikeOutlined />}
                  danger={feedback?.verdict === "not_useful"}
                  loading={savingFeedback}
                  onClick={() => submitFeedback("not_useful")}
                >
                  没用
                </Button>
                {feedback ? (
                  <Button size="small" type="link" onClick={clearFeedback} disabled={savingFeedback}>
                    撤销
                  </Button>
                ) : null}
              </Space>
              <div>
                <Typography.Text strong>断言与回主键验证</Typography.Text>
                <List
                  size="small"
                  dataSource={claims}
                  renderItem={(claim) => {
                    const check = byClaim[claimKey(claim.path, claim.value)];
                    return (
                      <List.Item>
                        <Space direction="vertical" size={2} style={{ width: "100%" }}>
                          <Space wrap>
                            <Tag color={check ? VERDICT_COLORS[check.verdict] || "default" : "default"}>
                              {check ? check.verdict : "未验证"}
                            </Tag>
                            <Typography.Text code>{claim.path}</Typography.Text>
                            <Typography.Text>{String(claim.value)}</Typography.Text>
                            <EvidenceIds ids={claim.evidence_ids} />
                          </Space>
                          {check && check.verdict !== "pass" ? (
                            <Typography.Text type="danger" style={{ fontSize: 12 }}>
                              主键值：{JSON.stringify(check.actual)}
                            </Typography.Text>
                          ) : null}
                        </Space>
                      </List.Item>
                    );
                  }}
                />
              </div>
              {(body.risks || []).length > 0 ? (
                <div>
                  <Typography.Text strong>风险</Typography.Text>
                  <div className="tag-list" style={{ marginTop: 4 }}>
                    {body.risks.map((item, index) => (
                      <Tag
                        key={`ai-risk-${index}`}
                        color={SEVERITY_COLORS[item.severity] || "default"}
                      >
                        {item.text}
                      </Tag>
                    ))}
                  </div>
                </div>
              ) : null}
              {(body.catalysts || []).length > 0 ? (
                <div>
                  <Typography.Text strong>催化</Typography.Text>
                  <div className="tag-list" style={{ marginTop: 4 }}>
                    {body.catalysts.map((item, index) => (
                      <Tag key={`ai-catalyst-${index}`} color="gold">
                        {item.text}
                      </Tag>
                    ))}
                  </div>
                </div>
              ) : null}
              {outcomes.length > 0 ? (
                <div>
                  <Typography.Text strong>T+N 走势核对</Typography.Text>
                  <div className="tag-list" style={{ marginTop: 4 }}>
                    {outcomes.map((item) => (
                      <Tag key={`outcome-${item.horizon_days}`} color={OUTCOME_COLORS[item.verdict]}>
                        T+{item.horizon_days} {item.verdict}
                        {item.realized_return === null || item.realized_return === undefined
                          ? ""
                          : ` ${(Number(item.realized_return) * 100).toFixed(2)}%`}
                      </Tag>
                    ))}
                  </div>
                </div>
              ) : null}
              {(body.missing || []).length > 0 ? (
                <div>
                  <Typography.Text strong>模型声明的证据缺口</Typography.Text>
                  <div className="tag-list" style={{ marginTop: 4 }}>
                    {body.missing.map((item) => (
                      <Tag key={item}>{item}</Tag>
                    ))}
                  </div>
                </div>
              ) : null}
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                模型 {llm.model} · 证据 {llm.evidence_hash?.slice(0, 12)} · 不进入信号/回测/交易路径
              </Typography.Text>
            </Space>
          ),
        },
      ]}
    />
  );
}

function CardBlock({ card, llm }) {
  const levels = card.levels || {};
  const evidence = card.evidence || {};
  return (
    <Card
      size="small"
      title={
        <Space wrap>
          <Tag color={CONCLUSION_COLORS[card.conclusion] || "default"}>{card.conclusion}</Tag>
          <StockLink symbol={card.symbol} name={card.name} />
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
        <AiAnalysisBlock llm={llm} />
      </Space>
    </Card>
  );
}

export default function DecisionPage() {
  const [searchParams] = useSearchParams();
  const dateParam = searchParams.get("date");
  const { tradeDate, setTradeDate, error: calendarError } = useLatestTradeDate(dateParam, { dataOnly: true });
  const [payload, setPayload] = useState(null);
  const [llmBySymbol, setLlmBySymbol] = useState({});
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

  useEffect(() => {
    if (!payload?.trade_date) {
      setLlmBySymbol({});
      return undefined;
    }
    let cancelled = false;
    const day = payload.trade_date;
    api
      .get(`/api/llm/analysis/${day}`)
      .then(async (rows) => {
        const entries = await Promise.all(
          (rows || []).map(async (row) => {
            try {
              const detail = await api.get(`/api/llm/analysis/${day}/${row.symbol}`);
              return [row.symbol, detail];
            } catch {
              return [row.symbol, { ...row, checks: { claims: [], outcomes: [] } }];
            }
          }),
        );
        if (!cancelled) {
          setLlmBySymbol(Object.fromEntries(entries));
        }
      })
      .catch(() => {
        if (!cancelled) {
          setLlmBySymbol({});
        }
      });
    return () => {
      cancelled = true;
    };
  }, [payload]);

  const overview = payload?.market?.overview || {};
  const breadth = overview.breadth || {};
  const limitStats = overview.limit_stats || {};
  const sentiment = overview.sentiment || {};
  const gates = payload?.data_quality?.gates || [];
  const failedGates = gates.filter((gate) => gate.status !== "pass");

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      {calendarError ? <Alert type="error" showIcon message="无法确定最近交易日" description={calendarError} /> : null}
      <Space wrap>
        <Typography.Title level={4} style={{ margin: 0 }}>
          决策仪表盘
        </Typography.Title>
        <DatePicker
          value={tradeDate}
          onChange={(value) => value && setTradeDate(value)}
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
                  <CardBlock
                    key={`${card.strategy_id}-${card.symbol}`}
                    card={card}
                    llm={llmBySymbol[card.symbol]}
                  />
                ))}
              </Space>
            )}
          </Space>
        )}
      </Spin>
    </Space>
  );
}
