import { useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Collapse,
  Empty,
  Input,
  List,
  Popconfirm,
  Row,
  Space,
  Spin,
  Tag,
  Typography,
} from "antd";
import { api, errorText } from "../api.js";

const ROLE_LABEL = { user: "我", assistant: "助手", tool: "工具" };
const STATUS_COLORS = {
  ok: "success",
  budget_exceeded: "warning",
  turn_limit: "warning",
  timeout: "warning",
  llm_error: "error",
};
const STATUS_LABEL = {
  ok: "完成",
  budget_exceeded: "预算超限",
  turn_limit: "轮数上限",
  timeout: "超时停止",
  llm_error: "模型失败",
};

function TurnBlock({ turn }) {
  if (turn.role === "tool") {
    return (
      <List.Item>
        <Space direction="vertical" size={2} style={{ width: "100%" }}>
          <Space wrap>
            <Tag color="blue">工具</Tag>
            <Typography.Text code>{turn.tool_name}</Typography.Text>
            {(turn.source_refs || []).map((ref) => (
              <Tag key={ref}>{ref}</Tag>
            ))}
          </Space>
          <Collapse
            size="small"
            items={[
              {
                key: "result",
                label: "调用参数与返回",
                children: (
                  <pre style={{ margin: 0, whiteSpace: "pre-wrap", fontSize: 12 }}>
                    {JSON.stringify(
                      { args: turn.tool_args, result: turn.tool_result },
                      null,
                      2,
                    )}
                  </pre>
                ),
              },
            ]}
          />
        </Space>
      </List.Item>
    );
  }
  return (
    <List.Item>
      <Space direction="vertical" size={4} style={{ width: "100%" }}>
        <Space wrap>
          <Tag color={turn.role === "user" ? "default" : "green"}>
            {ROLE_LABEL[turn.role] || turn.role}
          </Tag>
          {turn.tokens ? <Typography.Text type="secondary">tokens {turn.tokens}</Typography.Text> : null}
        </Space>
        <Typography.Paragraph style={{ marginBottom: 0, whiteSpace: "pre-wrap" }}>
          {turn.content || "（空）"}
        </Typography.Paragraph>
        {(turn.source_refs || []).length > 0 ? (
          <Space wrap>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              来源
            </Typography.Text>
            {turn.source_refs.map((ref) => (
              <Tag key={ref}>{ref}</Tag>
            ))}
          </Space>
        ) : null}
      </Space>
    </List.Item>
  );
}

export default function AgentPage() {
  const [disabled, setDisabled] = useState(false);
  const [sessions, setSessions] = useState([]);
  const [active, setActive] = useState(null);
  const [message, setMessage] = useState("");
  const [budget, setBudget] = useState(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [sending, setSending] = useState(false);
  const exportSession = async (push) => {
    const url = `/api/agent/sessions/${active.session_id}`;
    try {
      if (push) {
        const result = await api.post(`${url}/push?confirm=true`, {});
        if (!result.ok) setError("推送未完成，请核对通知通道与重复投递记录");
        return;
      }
      const result = await api.get(`${url}/markdown`);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob([result.markdown], { type: "text/markdown" }));
      link.download = `问股-${active.session_id}.md`;
      link.click();
      URL.revokeObjectURL(link.href);
    } catch (error) {
      setError(errorText(error));
    }
  };

  const closed = active?.status === "closed";
  const userTurns = useMemo(
    () => (active?.turns || []).filter((item) => item.role === "user").length,
    [active],
  );

  const loadSessions = async () => {
    setLoading(true);
    try {
      const rows = await api.get("/api/agent/sessions", { limit: 20 });
      setSessions(rows || []);
      setDisabled(false);
      return rows || [];
    } catch (err) {
      if (err.status === 503) {
        setDisabled(true);
      } else {
        setError(errorText(err));
      }
      return [];
    } finally {
      setLoading(false);
    }
  };

  const openSession = async (sessionId) => {
    try {
      const detail = await api.get(`/api/agent/sessions/${sessionId}`);
      setActive(detail);
      setBudget(null);
      setError("");
    } catch (err) {
      if (err.status === 503) {
        setDisabled(true);
      } else {
        setError(errorText(err));
      }
    }
  };

  useEffect(() => {
    loadSessions().then((rows) => {
      if (rows.length > 0) {
        openSession(rows[0].session_id);
      }
    });
  }, []);

  const send = async () => {
    const text = message.trim();
    if (!text || sending || closed) {
      return;
    }
    setSending(true);
    setError("");
    try {
      const payload = await api.post("/api/agent/chat", {
        session_id: active?.session_id || null,
        message: text,
      });
      setMessage("");
      setBudget(payload.budget || null);
      await openSession(payload.session_id);
      await loadSessions();
    } catch (err) {
      if (err.status === 503) {
        setDisabled(true);
      } else {
        setError(errorText(err));
      }
    } finally {
      setSending(false);
    }
  };

  const closeSession = async (sessionId) => {
    try {
      await api.del(`/api/agent/sessions/${sessionId}`);
      if (active?.session_id === sessionId) {
        await openSession(sessionId);
      }
      await loadSessions();
    } catch (err) {
      setError(errorText(err));
    }
  };

  if (disabled) {
    return (
      <Alert
        type="info"
        showIcon
        message="Agent 策略问股未启用"
        description="默认关闭。在 .env 设置 QUANT_AGENT_ENABLED=1 并配置 DEEPSEEK_API_KEY 后重启服务；关闭时不会发出任何外部请求。"
      />
    );
  }

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      {error ? <Alert type="error" showIcon message={error} closable onClose={() => setError("")} /> : null}
      <Row gutter={12}>
        <Col xs={24} lg={8}>
          <Card
            size="small"
            title={`会话（${sessions.length}）`}
            extra={<Button size="small" onClick={loadSessions} loading={loading}>刷新</Button>}
          >
            {sessions.length === 0 ? (
              <Empty description="还没有会话，右侧直接提问即可新建" />
            ) : (
              <List
                size="small"
                dataSource={sessions}
                renderItem={(item) => (
                  <List.Item
                    actions={[
                      item.status === "open" ? (
                        <Button
                          key="close"
                          type="link"
                          size="small"
                          danger
                          onClick={() => closeSession(item.session_id)}
                        >
                          关闭
                        </Button>
                      ) : (
                        <Tag key="closed">已关闭</Tag>
                      ),
                    ]}
                  >
                    <List.Item.Meta
                      title={
                        <Typography.Link onClick={() => openSession(item.session_id)}>
                          {item.title || item.session_id.slice(0, 8)}
                        </Typography.Link>
                      }
                      description={
                        <Space wrap size={4}>
                          <Tag color={item.status === "open" ? "green" : "default"}>{item.status}</Tag>
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            {item.turn_count} 轮 · {item.updated_at || ""}
                          </Typography.Text>
                        </Space>
                      }
                    />
                  </List.Item>
                )}
              />
            )}
          </Card>
        </Col>
        <Col xs={24} lg={16}>
          <Card
            size="small"
            title={active?.title || "新的提问"}
            extra={
              <Space wrap>
                {active ? <Tag color={closed ? "default" : "green"}>{active.status}</Tag> : null}
                <Tag>{userTurns}/20 轮</Tag>
                {active?.session_id && <>
                  <Button size="small" onClick={() => exportSession(false)}>导出 Markdown</Button>
                  <Popconfirm title="向已配置的报告通道推送完整问答？" onConfirm={() => exportSession(true)}>
                    <Button size="small">推送</Button>
                  </Popconfirm>
                </>}
                {budget ? (
                  <>
                    <Tag color={STATUS_COLORS[budget.stopped_reason] || "blue"}>
                      {STATUS_LABEL[budget.stopped_reason] || "预算内"}
                    </Tag>
                    <Tag>
                      工具 {budget.tool_calls}/{budget.max_tool_calls}
                    </Tag>
                    <Tag>
                      tokens {budget.tokens}/{budget.max_tokens}
                    </Tag>
                    <Tag>{(budget.elapsed_ms / 1000).toFixed(1)}s</Tag>
                  </>
                ) : null}
              </Space>
            }
          >
            <Spin spinning={sending}>
              {(active?.turns || []).length === 0 ? (
                <Empty description="例如：昨天策略选了什么？这只票为什么入选？最近有什么新闻？" />
              ) : (
                <List
                  size="small"
                  dataSource={active.turns}
                  renderItem={(turn) => <TurnBlock key={turn.turn_id || `${turn.role}-${turn.created_at}`} turn={turn} />}
                />
              )}
            </Spin>
            <Space.Compact style={{ width: "100%", marginTop: 12 }}>
              <Input
                value={message}
                onChange={(event) => setMessage(event.target.value)}
                onPressEnter={send}
                placeholder={closed ? "会话已关闭，请新建会话" : "输入问题，Enter 发送"}
                disabled={closed || sending}
                maxLength={2000}
              />
              <Button type="primary" onClick={send} loading={sending} disabled={closed}>
                发送
              </Button>
            </Space.Compact>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              助手只读查询主键数据并引用来源，不写库、不下单；回答不构成投资建议。
            </Typography.Text>
          </Card>
        </Col>
      </Row>
    </Space>
  );
}
