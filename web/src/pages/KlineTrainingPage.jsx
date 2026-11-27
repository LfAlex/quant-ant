import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert, Button, Card, Checkbox, Col, Descriptions, Dropdown, Empty, Modal, Progress, Radio, Row,
  Space, Spin, Statistic, Table, Tag, Typography,
} from "antd";
import { CheckCircleOutlined, PauseCircleOutlined, PlayCircleOutlined } from "@ant-design/icons";
import { api, errorText } from "../api.js";
import EChart from "../components/EChart.jsx";
import { buildIntradayOption } from "../components/intraday.js";
import { isMinutePeriod } from "../components/useStockKline.js";
import KLineChartView, {
  buildCandleTooltip, formatSequenceTime, toSequentialChartData,
} from "../components/KLineChartView.jsx";

const INDICATOR_OPTIONS = [
  { label: "MA", value: "ma" }, { label: "BOLL", value: "boll" },
  { label: "VOL", value: "volume" }, { label: "MACD", value: "macd" },
  { label: "KDJ", value: "kdj" }, { label: "RSI", value: "rsi" },
];
const DEFAULT_INDICATORS = { ma: true, boll: false, volume: true, macd: true, kdj: false, rsi: false };
const ACTION_TEXT = { buy: "买入", sell: "卖出", hold: "观望" };
const POSITION_OPTIONS = [
  { key: "full", label: "全仓", denominator: 1 },
  { key: "half", label: "半仓", denominator: 2 },
  { key: "third", label: "三分之一仓", denominator: 3 },
  { key: "quarter", label: "四分之一仓", denominator: 4 },
];
export const PERIOD_TEXT = {
  intraday: "分时", day: "日线", week: "周线", month: "月线",
  5: "5 分钟", 10: "10 分钟", 15: "15 分钟", 30: "30 分钟", 60: "60 分钟",
};
const BASE_PERIODS = ["day", "week", "month"];
const TRAINING_MINUTE_PERIODS = ["5", "10", "15", "30", "60"];

function number(value, digits = 2) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--";
  return Number(value).toFixed(digits);
}

function money(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--";
  return Number(value).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function percent(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--";
  return `${Number(value) > 0 ? "+" : ""}${number(value)}%`;
}

function valueColor(value) {
  return { color: Number(value) > 0 ? "#d9363e" : Number(value) < 0 ? "#159a75" : undefined };
}

export function mergeTrainingBars(...groups) {
  const byCursor = new Map();
  for (const group of groups) {
    for (const bar of group || []) byCursor.set(bar.cursor, bar);
  }
  return [...byCursor.values()].sort((a, b) => a.cursor - b.cursor);
}

export function toTrainingChartData(bar) {
  return {
    ...toSequentialChartData(bar),
    timestamp: Number.isInteger(bar.cursor) ? bar.cursor + 1 : bar.seq,
    ma5: bar.ma?.["5"], ma10: bar.ma?.["10"], ma20: bar.ma?.["20"], ma60: bar.ma?.["60"],
  };
}

export function formatTrainingChartTime(timestamp, bars, minute = false) {
  const bar = bars.find((item) => item.timestamp === timestamp);
  if (minute && bar?.time) {
    return bar.datetime
      ? String(bar.datetime).replace("T", " ").slice(0, 16)
      : `${formatSequenceTime(timestamp)} ${bar.time}`;
  }
  return formatSequenceTime(timestamp);
}

export function trainingActionTime(record, minute = false) {
  const currentClose = record.price_source === "close";
  if (minute && Number.isInteger(record.execution_minute_cursor)) {
    const execution = `第 ${record.execution_minute_cursor + 1} 根`;
    if (currentClose) return execution;
    const revealed = `第 ${record.revealed_minute_cursor + 1} 根`;
    return execution === revealed ? execution : `${execution} / ${revealed}`;
  }
  if (currentClose) return `第 ${record.execution_index + 1} 日`;
  return record.execution_index === record.revealed_index
    ? `第 ${record.seq} 日`
    : `第 ${record.execution_index + 1} / ${record.seq} 日`;
}

export function buildTrainingTooltip({ current, latestClose }) {
  const rows = buildCandleTooltip({ current });
  if (current.date) rows.splice(1, 0, { title: "真实日期", value: current.date });
  const sincePct = Number(current.close) > 0 && Number.isFinite(Number(latestClose))
    ? (Number(latestClose) / Number(current.close) - 1) * 100
    : null;
  const sinceColor = sincePct > 0 ? "#d9363e" : sincePct < 0 ? "#159a75" : "#999";
  rows.push({
    title: "至今涨跌幅",
    value: { text: sincePct === null ? "--" : `${sincePct > 0 ? "+" : ""}${sincePct.toFixed(2)}%`, color: sinceColor },
  });
  return rows;
}

export function buildEquityOption(points = []) {
  return {
    animation: false,
    tooltip: { trigger: "axis", valueFormatter: (value) => money(value) },
    grid: { left: 84, right: 28, top: 30, bottom: 48 },
    xAxis: { type: "category", data: points.map((point) => `第 ${point.seq} 根`) },
    yAxis: { type: "value", scale: true, name: "总权益（元）" },
    series: [{
      name: "总权益", type: "line", data: points.map((point) => point.equity),
      showSymbol: false, lineStyle: { color: "#2f6fed", width: 2 },
    }],
  };
}

export function buildPositionItems(action, quantity = 0) {
  return POSITION_OPTIONS.map((option) => ({
    key: option.key,
    label: action === "sell" && option.key === "full"
      ? "全部卖出"
      : `${option.label}${action === "buy" ? "买入" : "卖出"}`,
    disabled: action === "sell" && option.key !== "full" && quantity < option.denominator * 100,
  }));
}

export function trainingChipCursor(crosshair) {
  const cursor = crosshair?.kLineData?.cursor;
  return Number.isInteger(cursor) && cursor >= 0 ? cursor : null;
}

export function trainingChipCacheKey(sessionId, period, revision, cursor) {
  return `${sessionId}:${period}:${revision}:${cursor}`;
}

export function fetchTrainingChips(client, sessionId, period, cursor) {
  return client.get(`/api/kline-training/sessions/${sessionId}/chip-distribution`, {
    period, cursor,
  });
}

export function submitTrainingAction(client, sessionId, action, expectedRevision, period, position) {
  return client.post(`/api/kline-training/sessions/${sessionId}/actions`, {
    action,
    expected_revision: expectedRevision,
    ...(period ? { period } : {}),
    ...(position && position !== "full" ? { position } : {}),
  });
}

export function trainingActionDisabled(session, action, pending) {
  if (!session || session.status !== "active" || pending) return true;
  if (session.next_available?.[session.period] === false) return true;
  if (action === "buy") return Number(session.account.cash) <= 0;
  if (action === "sell") return session.account.quantity === 0;
  return false;
}

export function trainingShortcutAction(event) {
  if (event.repeat || event.ctrlKey || event.metaKey || event.altKey) return null;
  const target = event.target;
  if (
    target?.isContentEditable
    || target?.closest?.("input, textarea, select, [contenteditable='true']")
  ) return null;
  const action = { b: "buy", s: "sell", enter: "hold" }[String(event.key || "").toLowerCase()];
  if (!action) return null;
  // 快捷键与仓位菜单共用同一命令结构，Shift 仅将买卖调整为半仓。
  return { action, position: event.shiftKey && action !== "hold" ? "half" : "full" };
}

export function shouldRefreshCareer(previousSession, nextSession) {
  return previousSession?.status === "active" && nextSession?.status === "finished";
}

export function careerResetText(resetReason) {
  if (resetReason === "bankruptcy") return "爆仓，已重置为 1 万元";
  if (resetReason === "windfall") return "暴富，已重置为 1 万元";
  return "";
}

export function trainingDateRange(startDate, endDate) {
  return startDate && endDate ? `${startDate} 至 ${endDate}` : "--";
}

export function trainingReturnText(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--";
  const label = Number(value) > 0 ? "盈利" : Number(value) < 0 ? "亏损" : "持平";
  return `${percent(value)} · ${label}`;
}

function AccountPanel({ account }) {
  const items = [
    ["现金", money(account.cash), undefined],
    ["持仓数量", `${account.quantity} 股`, undefined],
    ["当前仓位", `${number(account.position_pct)}%`, undefined],
    ["持仓市值", money(account.market_value), undefined],
    ["浮动盈亏", money(account.floating_pnl), valueColor(account.floating_pnl)],
    ["总权益", money(account.total_equity), valueColor(account.total_equity - account.initial_cash)],
    ["当局收益率", trainingReturnText(account.training_return_pct), valueColor(account.training_return_pct)],
  ];
  return (
    <Row gutter={[12, 12]}>
      {items.map(([title, value, style]) => (
        <Col key={title} xs={12} sm={8} lg={4} flex="auto">
          <Statistic title={title} value={value} valueStyle={{ fontSize: 20, ...style }} />
        </Col>
      ))}
    </Row>
  );
}

function CareerPanel({ career, loading, onRefresh }) {
  const items = career ? [
    ["当前余额", `${money(career.balance)} 元`, career.balance - career.initial_balance],
    ["当前轮次", `第 ${career.cycle_no} 轮`, 0],
    ["亏损局数", career.loss_count, 0],
    ["爆仓次数", career.bankruptcy_count, 0],
    ["暴富次数", career.windfall_count, 0],
  ] : [];
  return (
    <Card title="模拟生涯账户" loading={loading && !career} extra={<Button onClick={onRefresh} loading={loading}>刷新</Button>}>
      {career ? (
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <Row gutter={[12, 12]}>
            {items.map(([title, value, source]) => (
              <Col key={title} xs={12} sm={8} lg={4} flex="auto">
                <Statistic title={title} value={value} valueStyle={{ fontSize: 20, ...valueColor(source) }} />
              </Col>
            ))}
          </Row>
          <Typography.Text type="secondary">
            每局结束按训练收益率复利结算；余额低于 {money(career.bankruptcy_threshold)} 元爆仓，
            达到 {money(career.windfall_threshold)} 元暴富；触发后均重置为 {money(career.initial_balance)} 元并进入下一轮。
          </Typography.Text>
        </Space>
      ) : null}
    </Card>
  );
}

function ResultPanel({ session }) {
  const result = session.result;
  if (!result) return null;
  const settlement = session.career_settlement;
  const resetText = careerResetText(settlement?.reset_reason);
  const forced = session.actions.some((item) => item.forced);
  const metrics = [
    ["训练收益率", percent(result.training_return_pct), result.training_return_pct],
    ["买入持有基准", percent(result.buy_hold_return_pct), result.buy_hold_return_pct],
    ["超额收益", percent(result.excess_return_pct), result.excess_return_pct],
    ["最大回撤", `${number(result.max_drawdown_pct)}%`, -result.max_drawdown_pct],
    ["已闭合往返", result.closed_round_trips, 0],
    ["往返胜率", result.win_rate_pct === null ? "--" : `${number(result.win_rate_pct)}%`, 0],
  ];
  const roundTripColumns = [
    { title: "买入根", dataIndex: "buy_index", render: (value) => `第 ${value + 1} 根` },
    { title: "买入价", dataIndex: "buy_price", render: number },
    { title: "数量", dataIndex: "quantity", render: (value) => `${value} 股` },
    { title: "卖出根", dataIndex: "sell_index", render: (value) => `第 ${value + 1} 根` },
    { title: "卖出价", dataIndex: "sell_price", render: number },
    { title: "卖出方式", dataIndex: "forced", render: (value, record) => value ? "被动卖出（收盘）" : record.sell_price_source === "close" ? "主动卖出（收盘）" : "主动卖出（开盘）" },
    { title: "往返盈亏", dataIndex: "pnl", render: (value) => <span style={valueColor(value)}>{money(value)}</span> },
    { title: "往返收益", dataIndex: "return_pct", render: percent },
  ];
  return (
    <>
      <Card title="训练结果" extra={<Tag color="success">{result.end_reason === "natural" ? "自然结束" : "提前结束"}</Tag>}>
        <Descriptions bordered size="small" column={{ xs: 1, sm: 2 }}>
          <Descriptions.Item label="股票">{session.identity.name}（{session.identity.symbol}）</Descriptions.Item>
          <Descriptions.Item label="训练周期">{session.period_mode === "switchable" ? "日/周/月可切换" : PERIOD_TEXT[session.period]}</Descriptions.Item>
          <Descriptions.Item label="已揭示真实区间">{trainingDateRange(session.bars[0]?.date, session.bars.at(-1)?.date)}</Descriptions.Item>
          <Descriptions.Item label="期末权益">{money(result.final_equity)} 元</Descriptions.Item>
          <Descriptions.Item label="结束持仓">
            {session.account.quantity} 股{forced ? "（持仓已按最后收盘价被动卖出）" : ""}
          </Descriptions.Item>
        </Descriptions>
        <Row gutter={[16, 16]} style={{ marginTop: 20 }}>
          {metrics.map(([title, value, source]) => (
            <Col key={title} xs={12} sm={8} lg={4}>
              <Statistic title={title} value={value} valueStyle={{ fontSize: 20, ...valueColor(source) }} />
            </Col>
          ))}
        </Row>
        {settlement ? (
          <>
            <Descriptions title="生涯结算" bordered size="small" column={{ xs: 1, sm: 2 }} style={{ marginTop: 20 }}>
              <Descriptions.Item label="局前余额">{money(settlement.balance_before)} 元</Descriptions.Item>
              <Descriptions.Item label="按收益率结算">{money(settlement.settled_balance)} 元</Descriptions.Item>
              <Descriptions.Item label="当前生涯余额">{money(settlement.balance_after)} 元</Descriptions.Item>
              <Descriptions.Item label="结算轮次">第 {settlement.cycle_no} 轮</Descriptions.Item>
            </Descriptions>
            {resetText ? <Alert type={settlement.reset_reason === "bankruptcy" ? "error" : "warning"} showIcon message={resetText} style={{ marginTop: 16 }} /> : null}
          </>
        ) : null}
      </Card>
      <Card title="权益曲线"><EChart option={buildEquityOption(session.equity_curve)} height={300} /></Card>
      <Card title="已闭合往返明细">
        <Table rowKey={(item) => `${item.buy_index}-${item.sell_index}`} columns={roundTripColumns} dataSource={result.round_trips} pagination={false} locale={{ emptyText: "暂无已闭合往返" }} scroll={{ x: 1000 }} size="small" />
      </Card>
    </>
  );
}

export default function KlineTrainingPage() {
  const navigate = useNavigate();
  const [history, setHistory] = useState([]);
  const [career, setCareer] = useState(null);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [careerLoading, setCareerLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [totalBars, setTotalBars] = useState(150);
  const [error, setError] = useState("");

  const loadCareer = useCallback(async () => {
    setCareerLoading(true);
    try { setCareer(await api.get("/api/kline-training/career")); }
    catch (err) { setError(errorText(err)); }
    finally { setCareerLoading(false); }
  }, []);
  const loadHistory = useCallback(async () => {
    setHistoryLoading(true);
    try { setHistory(await api.get("/api/kline-training/sessions", { limit: 50 })); }
    catch (err) { setError(errorText(err)); }
    finally { setHistoryLoading(false); }
  }, []);
  useEffect(() => { loadHistory(); loadCareer(); }, [loadHistory, loadCareer]);

  const activeTraining = history.find((item) => item.status === "active");
  const createDisabled = creating || historyLoading || Boolean(activeTraining);
  const createTraining = async () => {
    if (createDisabled) return;
    setCreating(true);
    setError("");
    try {
      const payload = await api.post("/api/kline-training/sessions", { total_bars: totalBars });
      navigate(`/kline-training/${payload.session_id}`);
    } catch (err) {
      setError(errorText(err));
      if (err?.status === 409) await loadHistory();
    } finally { setCreating(false); }
  };

  const historyColumns = [
    { title: "创建时间", dataIndex: "created_at", render: (value) => new Date(value).toLocaleString("zh-CN") },
    { title: "状态", dataIndex: "status", render: (value) => <Tag color={value === "active" ? "processing" : "success"}>{value === "active" ? "已暂存" : "已结束"}</Tag> },
    { title: "周期", dataIndex: "period", render: (value, record) => record.period_mode === "switchable" ? "日/周/月可切换" : PERIOD_TEXT[value] || "日线" },
    { title: "股票", dataIndex: "identity", render: (value) => value ? `${value.name}（${value.symbol}）` : "双盲隐藏" },
    { title: "真实区间", render: (_, record) => trainingDateRange(record.start_date, record.end_date) },
    { title: "进度", render: (_, record) => `第 ${record.visible_count} / ${record.total_bars} 个交易日` },
    { title: "操作数", dataIndex: "action_count" },
    { title: "训练收益", dataIndex: "result", render: (value) => value ? percent(value.training_return_pct) : "--" },
    { title: "生涯余额", dataIndex: "career_settlement", render: (value) => value ? (
      <Space size={4}><span>{money(value.balance_after)} 元</span>{value.reset_reason ? <Tag color={value.reset_reason === "bankruptcy" ? "red" : "gold"}>{careerResetText(value.reset_reason)}</Tag> : null}</Space>
    ) : "--" },
    { title: "操作", dataIndex: "session_id", render: (value, record) => (
      <Button type="link" onClick={() => navigate(record.status === "active" ? `/kline-training/${value}` : `/kline-training/replay/${value}`)}>
        {record.status === "active" ? "继续训练" : "只读回溯"}
      </Button>
    ) },
  ];

  return (
    <div className="page-stack">
      <Card>
        <div className="section-title">
          <Space direction="vertical" size={2}>
            <Typography.Title level={4} style={{ margin: 0 }}>K 线双盲训练</Typography.Title>
            <Typography.Text type="secondary">同一局随时切换分时、日周月或分钟 K 线，隐藏身份与真实日期，按当前周期训练买卖决策。</Typography.Text>
          </Space>
          <Space wrap>
            <Typography.Text>本局初始资金：{career ? `${money(career.balance)} 元（当前生涯余额）` : "读取中"}</Typography.Text>
            <Typography.Text>训练天数</Typography.Text>
            <Radio.Group
              value={totalBars}
              disabled={createDisabled}
              onChange={(event) => setTotalBars(event.target.value)}
              optionType="button"
              buttonStyle="solid"
              options={[60, 90, 150].map((value) => ({ value, label: `${value} 天` }))}
            />
            <Button type="primary" icon={<PlayCircleOutlined />} loading={creating} disabled={createDisabled} onClick={createTraining}>开始新训练</Button>
          </Space>
        </div>
        {creating ? (
          <Alert
            type="info"
            showIcon
            style={{ marginTop: 16 }}
            message="正在准备真实历史分钟数据；首次创建需要下载并逐日校验，可能等待较久，缓存命中后会更快。"
          />
        ) : null}
        {activeTraining ? (
          <Alert
            type="warning"
            showIcon
            style={{ marginTop: 16 }}
            message={`第 ${activeTraining.visible_count} / ${activeTraining.total_bars} 个交易日的训练已暂存，结算前不能开始新训练。`}
            action={<Button size="small" onClick={() => navigate(`/kline-training/${activeTraining.session_id}`)}>继续训练</Button>}
          />
        ) : null}
      </Card>
      <CareerPanel career={career} loading={careerLoading} onRefresh={loadCareer} />
      {error ? <Alert type="error" showIcon closable message={error} onClose={() => setError("")} /> : null}
      <Card>
        <Alert type="info" showIcon message="训练规则" description="每局可选 60、90 或 150 个完整交易日，从第 1 天开始；初始展示训练前历史及第 1 个训练日，历史不计入训练进度。新训练支持分时、日/周/月及 5/10/15/30/60 分钟视图并共享账户；分钟操作在下一周期首根 5 分钟 K 线开盘成交，日/周/月操作仍在下一周期首个交易日开盘成交。真实历史只有 5 分钟粒度，无法可靠回补 1 分钟，因此训练不开放 1 分钟。只做多，按剩余现金或当前持仓选择全仓、半仓、三分之一仓或四分之一仓，可重复加减仓，100 股整数倍；同一时间仅保留一局未完成训练，暂存后可继续，结束仍有持仓时按最后已揭示价格被动卖出。初始资金取点击创建时的生涯账户余额，佣金 0.03%（最低 5 元），卖出印花税 0.05%，滑点为 0。" />
      </Card>
      <Card title="训练记录" extra={<Button onClick={loadHistory}>刷新</Button>}>
        <Table rowKey="session_id" columns={historyColumns} dataSource={history} loading={historyLoading} pagination={{ pageSize: 10, hideOnSinglePage: true }} locale={{ emptyText: "暂无训练记录，点击“开始新训练”创建第一局" }} scroll={{ x: 1400 }} size="small" />
      </Card>
    </div>
  );
}

export function KlineTrainingSessionPage({ replay = false }) {
  const { sessionId } = useParams();
  const navigate = useNavigate();
  const [session, setSession] = useState(null);
  const [period, setPeriod] = useState("day");
  const [contextBars, setContextBars] = useState([]);
  const [loading, setLoading] = useState(true);
  const [pending, setPending] = useState(false);
  const [finishOpen, setFinishOpen] = useState(false);
  const [error, setError] = useState("");
  const [indicators, setIndicators] = useState(DEFAULT_INDICATORS);
  const [collapsed, setCollapsed] = useState({});
  const [chips, setChips] = useState(null);
  const [chipLoading, setChipLoading] = useState(false);
  const pendingRef = useRef(false);
  const sessionRequestRef = useRef(0);
  const contextVersionRef = useRef(0);
  const chipCacheRef = useRef(new Map());
  const chipRequestRef = useRef(0);
  const chipTimerRef = useRef(null);
  const chipKeyRef = useRef(null);

  const loadSession = useCallback(async (id, requestedPeriod) => {
    const requestId = ++sessionRequestRef.current;
    setLoading(true);
    try {
      const payload = await api.get(`/api/kline-training/sessions/${id}`, { period: requestedPeriod });
      if (requestId !== sessionRequestRef.current) return null;
      setSession(payload);
      if (payload.period !== requestedPeriod) setPeriod(payload.period);
      if (payload.status === "finished" && !replay) navigate(`/kline-training/replay/${id}`, { replace: true });
      if (payload.status === "active" && replay) navigate(`/kline-training/${id}`, { replace: true });
      return payload;
    } catch (err) {
      if (requestId === sessionRequestRef.current) setError(errorText(err));
      return null;
    } finally {
      if (requestId === sessionRequestRef.current) setLoading(false);
    }
  }, [navigate, replay]);

  useEffect(() => {
    contextVersionRef.current += 1;
    setError("");
    setSession((current) => current?.session_id === sessionId ? current : null);
    setContextBars([]);
    loadSession(sessionId, period);
  }, [sessionId, period, loadSession]);

  const acceptFinished = (payload) => {
    setSession(payload);
    if (payload.period !== period) setPeriod(payload.period);
    if (payload.status === "finished") navigate(`/kline-training/replay/${payload.session_id}`);
  };
  const act = async (action, position = "full") => {
    if (replay || !session || pendingRef.current || trainingActionDisabled(session, action, false)) return;
    pendingRef.current = true;
    setPending(true);
    setError("");
    try { acceptFinished(await submitTrainingAction(api, session.session_id, action, session.revision, period, position)); }
    catch (err) {
      setError(errorText(err));
      if (err?.status === 409) await loadSession(session.session_id, period);
    } finally { pendingRef.current = false; setPending(false); }
  };
  const finish = () => {
    if (replay || !session || pendingRef.current || session.status !== "active") return;
    setFinishOpen(true);
  };
  const settleEarly = async () => {
    if (!session || pendingRef.current) return;
    pendingRef.current = true;
    setPending(true);
    try {
      const payload = await api.post(`/api/kline-training/sessions/${session.session_id}/finish`, { expected_revision: session.revision });
      setFinishOpen(false);
      acceptFinished(payload);
    } catch (err) {
      setError(errorText(err));
      if (err?.status === 409) await loadSession(session.session_id, period);
    } finally { pendingRef.current = false; setPending(false); }
  };
  const stash = () => {
    if (pendingRef.current) return;
    setFinishOpen(false);
    navigate("/kline-training");
  };

  const loadData = useCallback(async ({ direction, cursor }) => {
    if (!session?.has_context || (direction === "after" && !replay)) {
      return { bars: [], has_more_before: false, has_more_after: false };
    }
    const contextVersion = contextVersionRef.current;
    try {
      const page = await api.get(`/api/kline-training/sessions/${session.session_id}/bars`, {
        cursor, direction, limit: 80, period,
      });
      if (contextVersion === contextVersionRef.current) {
        setContextBars((current) => mergeTrainingBars(current, page.bars));
      }
      return { ...page, bars: page.bars.map(toTrainingChartData) };
    } catch (err) {
      if (contextVersion === contextVersionRef.current) setError(errorText(err));
      throw err;
    }
  }, [session?.session_id, session?.has_context, replay, period]);

  const requestChips = useCallback((cursor) => {
    if (
      !session || session.session_id !== sessionId || session.period !== period
      || period === "intraday" || !Number.isInteger(cursor)
    ) return;
    const revision = session.revision;
    const key = trainingChipCacheKey(sessionId, period, revision, cursor);
    if (chipKeyRef.current === key) return;
    chipKeyRef.current = key;
    window.clearTimeout(chipTimerRef.current);
    const requestId = ++chipRequestRef.current;
    const cached = chipCacheRef.current.get(key);
    if (cached) {
      setChips(cached);
      setChipLoading(false);
      return;
    }
    setChipLoading(true);
    // 快速划过时只计算最后停留的 K 线，旧请求不能覆盖新游标。
    chipTimerRef.current = window.setTimeout(() => {
      fetchTrainingChips(api, sessionId, period, cursor)
        .then((value) => {
          if (requestId !== chipRequestRef.current) return;
          chipCacheRef.current.set(key, value);
          setChips(value);
        })
        .catch((requestError) => {
          if (requestId === chipRequestRef.current) {
            setError(`筹码加载失败：${errorText(requestError)}`);
          }
        })
        .finally(() => {
          if (requestId === chipRequestRef.current) setChipLoading(false);
        });
    }, 120);
  }, [session, sessionId, period]);

  useEffect(() => {
    chipRequestRef.current += 1;
    window.clearTimeout(chipTimerRef.current);
    chipCacheRef.current.clear();
    chipKeyRef.current = null;
    setChips(null);
    setChipLoading(false);
    return () => {
      chipRequestRef.current += 1;
      window.clearTimeout(chipTimerRef.current);
    };
  }, [sessionId, session?.session_id, session?.revision, period]);

  useEffect(() => {
    const cursor = session?.bars?.at(-1)?.cursor;
    if (Number.isInteger(cursor)) requestChips(cursor);
  }, [session?.bars, requestChips]);

  const handleChipCrosshair = useCallback((crosshair) => {
    const cursor = trainingChipCursor(crosshair);
    if (cursor !== null) requestChips(cursor);
  }, [requestChips]);

  const chartBars = useMemo(
    () => mergeTrainingBars(session?.bars, contextBars).map(toTrainingChartData),
    [session?.bars, contextBars],
  );
  const intradayOption = useMemo(
    () => buildIntradayOption(session?.bars || []),
    [session?.bars],
  );
  const readOnly = replay || session?.status === "finished";
  const actRef = useRef(act);
  actRef.current = act;
  useEffect(() => {
    if (readOnly || finishOpen) return undefined;
    const handleKeyDown = (event) => {
      const command = trainingShortcutAction(event);
      if (!command) return;
      event.preventDefault();
      actRef.current(command.action, command.position);
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [readOnly, finishOpen]);
  const isV5 = Number(session?.snapshot_version) >= 5;
  const minuteChart = isMinutePeriod(period);
  const actionColumns = [
    { title: minuteChart ? "成交/后续分钟根" : "成交/后续交易日", dataIndex: "seq", render: (_, record) => trainingActionTime(record, minuteChart) },
    { title: "操作周期", dataIndex: "period", render: (value) => PERIOD_TEXT[value] || "日线" },
    { title: "操作", dataIndex: "action", render: (value, record) => (
      <Tag color={value === "buy" ? "red" : value === "sell" ? "green" : "default"}>{record.forced ? "被动卖出" : ACTION_TEXT[value]}</Tag>
    ) },
    { title: "价格来源", dataIndex: "price_source", render: (value) => value === "close" ? "收盘价" : value === "open" ? "开盘价" : "--" },
    { title: "成交价", dataIndex: "price", render: (value) => value === null ? "--" : number(value) },
    { title: "数量", dataIndex: "quantity", render: (value) => value ? `${value} 股` : "--" },
    { title: "费用", dataIndex: "fees", render: (value) => money(value.total) },
    { title: "操作后现金", dataIndex: "cash_after", render: money },
    { title: "操作后权益", dataIndex: "equity_after", render: money },
  ];
  const periodToolbar = session ? (
    <>
      {session.period_mode === "switchable" ? (
        <Radio.Group
          size="small"
          value={minuteChart ? "" : period}
          disabled={pending}
          onChange={(event) => setPeriod(event.target.value)}
          optionType="button"
          buttonStyle="solid"
          options={(isV5 ? ["intraday", ...BASE_PERIODS] : BASE_PERIODS).map((value) => ({
            value, label: value === "intraday" ? "分时" : `${PERIOD_TEXT[value].slice(0, 1)} K`,
          }))}
        />
      ) : null}
      {isV5 ? (
        <Dropdown
          trigger={["hover"]}
          disabled={pending}
          menu={{
            items: [
              { key: "1", label: "1 分钟（真实历史不可回补）", disabled: true },
              ...TRAINING_MINUTE_PERIODS.map((value) => ({ key: value, label: `${value} 分钟` })),
            ],
            selectedKeys: minuteChart ? [period] : [],
            onClick: ({ key }) => setPeriod(key),
          }}
        >
          <Button size="small" type={minuteChart ? "primary" : "default"}>
            {minuteChart ? `${period} 分钟` : "分钟 K"}
          </Button>
        </Dropdown>
      ) : null}
      <Tag color="blue">{PERIOD_TEXT[session.period]}</Tag>
      {session.bars.at(-1)?.is_partial ? <Tag color="gold">当前{PERIOD_TEXT[session.period]}未完成</Tag> : null}
      <Tag>{readOnly ? "双向历史 · 只读" : "仅可加载历史"}</Tag>
    </>
  ) : null;

  return (
    <div className="page-stack">
      <Card>
        <div className="section-title">
          <Space direction="vertical" size={2}>
            <Typography.Title level={4} style={{ margin: 0 }}>{readOnly ? "K 线训练只读回溯" : "K 线双盲训练操作"}</Typography.Title>
            <Typography.Text type="secondary">{readOnly ? "仅查看冻结历史、模拟边界、买卖点与成绩，不允许交易操作。" : "可向前滑动加载训练前历史；未来行情、股票身份与真实日期保持隐藏。"}</Typography.Text>
          </Space>
          <Button onClick={() => navigate("/kline-training")}>训练记录</Button>
        </div>
      </Card>
      {error ? <Alert type="error" showIcon closable message={error} onClose={() => setError("")} /> : null}
      {!session && loading ? <Card><Spin style={{ display: "block", padding: 80, textAlign: "center" }} /></Card> : null}
      {session ? (
        <>
          <Card>
            <Space direction="vertical" size={12} style={{ width: "100%" }}>
              <div className="section-title">
                <Space><Tag color={session.status === "active" ? "processing" : "success"}>{session.status === "active" ? "训练中" : "只读回溯"}</Tag><Tag>{PERIOD_TEXT[session.period]}</Tag><Typography.Text strong>{session.period_mode === "switchable" ? `训练进度：第 ${session.visible_count} / ${session.total_bars} 个交易日` : `已显示 ${session.visible_count} / ${session.total_bars} 根训练 K 线`}</Typography.Text></Space>
                <Space wrap>
                  {!readOnly ? <Button danger onClick={finish} disabled={pending}>提前结束</Button> : null}
                </Space>
              </div>
              <Progress percent={Number((session.visible_count / session.total_bars * 100).toFixed(1))} />
              <Typography.Text type="secondary">{session.period_mode === "switchable" ? "初始资金为创建时生涯余额 · 当前已揭示 K 线收盘成交 · 操作后推进 · 多周期共享账户与日线进度" : "初始资金为创建时生涯余额 · 当前 K 线收盘成交 · 可选仓位买卖 · 结束持仓按收盘价被动卖出"}</Typography.Text>
              {session.status === "active" && session.next_available?.[session.period] === false ? <Alert type="warning" showIcon message={isV5 && !BASE_PERIODS.includes(session.period) ? "已到最后一根可见分钟 K 线，请切换其他周期或提前结束" : "后续周期超出训练区间，请切换日线完成尾段"} /> : null}
            </Space>
          </Card>
          {session.status === "finished" ? <ResultPanel session={session} /> : null}
          <Card
            title={readOnly ? "训练回溯图表" : "双盲训练图表"}
            extra={(
              <Checkbox.Group
                options={INDICATOR_OPTIONS.map((item) => ({ ...item, disabled: period === "intraday" }))}
                value={Object.keys(indicators).filter((key) => indicators[key])}
                onChange={(values) => setIndicators(Object.fromEntries(INDICATOR_OPTIONS.map((item) => [item.value, values.includes(item.value)])))}
              />
            )}
          >
            {period === "intraday" && isV5 ? (
              <>
                <Space wrap style={{ marginBottom: 12 }}>{periodToolbar}</Space>
                <Alert
                  type="info"
                  showIcon
                  style={{ marginBottom: 12 }}
                  message={readOnly
                    ? `展示 ${session.bars[0]?.date || "结束训练日"} 的 5 分钟分时，仅用于只读回溯。`
                    : "展示当前训练日已揭示的 5 分钟分时；活跃训练不显示真实日期。"}
                />
                {session.bars.length
                  ? <EChart option={intradayOption} height={410} />
                  : <Empty description="当前训练日暂无分时数据" />}
              </>
            ) : (
              <KLineChartView
                bars={chartBars}
                indicators={indicators}
                collapsed={collapsed}
                onCollapsedChange={setCollapsed}
                loading={loading}
                dataVersion={`${session.session_id}-${session.period}-${session.revision}`}
                formatTime={(timestamp) => formatTrainingChartTime(timestamp, chartBars, minuteChart)}
                formatTooltip={(args) => buildTrainingTooltip({ ...args, latestClose: session.bars.at(-1)?.close })}
                markers={session.actions}
                loadData={loadData}
                training={{
                  currentIndex: session.current_index,
                  status: session.status,
                  initialVisibleBars: session.initial_visible_bars,
                }}
                toolbar={(
                  <>
                    {periodToolbar}
                    {chipLoading ? <Tag>筹码计算中</Tag> : null}
                    {!chipLoading && chips?.average_cost != null ? (
                      <Typography.Text type="secondary" title="不复权价格 · 历史量价估算，非真实持仓">
                        筹码 成本 {Number(chips.average_cost).toFixed(2)}
                        · 获利 {Number(chips.profit_ratio_pct).toFixed(2)}%
                      </Typography.Text>
                    ) : null}
                  </>
                )}
                onCrosshairChange={handleChipCrosshair}
                chipDistribution={chips}
              />
            )}
          </Card>
          <Card title="训练账户">
            <AccountPanel account={session.account} />
            {!readOnly ? (
              <>
                <Typography.Paragraph type="secondary" style={{ marginTop: 20, marginBottom: 8 }}>
                  点击买卖按钮选择仓位；快捷键：B/S 全仓买卖 · Shift+B/S 半仓买卖 · Enter 观望；输入框内不生效
                </Typography.Paragraph>
                <Space size="large" wrap>
                  <Dropdown
                    trigger={["click"]}
                    placement="top"
                    disabled={trainingActionDisabled(session, "buy", pending)}
                    menu={{ items: buildPositionItems("buy"), onClick: ({ key }) => act("buy", key) }}
                  >
                    <Button type="primary" danger disabled={trainingActionDisabled(session, "buy", pending)}>买入（B）</Button>
                  </Dropdown>
                  <Dropdown
                    trigger={["click"]}
                    placement="top"
                    disabled={trainingActionDisabled(session, "sell", pending)}
                    menu={{ items: buildPositionItems("sell", session.account.quantity), onClick: ({ key }) => act("sell", key) }}
                  >
                    <Button style={{ color: "#159a75", borderColor: "#159a75" }} disabled={trainingActionDisabled(session, "sell", pending)}>卖出（S）</Button>
                  </Dropdown>
                  <Button icon={<PauseCircleOutlined />} disabled={trainingActionDisabled(session, "hold", pending)} onClick={() => act("hold")}>观望（Enter）</Button>
                  {pending ? <Typography.Text type="secondary">操作提交中，请勿重复点击</Typography.Text> : null}
                </Space>
              </>
            ) : <Tag icon={<CheckCircleOutlined />} color="success" style={{ marginTop: 20 }}>只读模式，无交易操作</Tag>}
          </Card>
          <Card title="操作明细">
            <Table rowKey={(item) => item.action_seq ?? `${item.decision_index}-${item.action}-${item.forced}`} columns={actionColumns} dataSource={session.actions} pagination={{ pageSize: 10, hideOnSinglePage: true }} locale={{ emptyText: <Empty description="暂无操作，可选择买入或观望开始推进" /> }} scroll={{ x: 950 }} size="small" />
          </Card>
          <Modal
            title="提前结束或暂存？"
            open={finishOpen}
            onCancel={() => { if (!pending) setFinishOpen(false); }}
            footer={[
              <Button key="continue" disabled={pending} onClick={() => setFinishOpen(false)}>继续训练</Button>,
              <Button key="stash" disabled={pending} onClick={stash}>暂存并退出</Button>,
              <Button key="settle" danger loading={pending} onClick={settleEarly}>卖出结算</Button>,
            ]}
          >
            <Typography.Paragraph>暂存会保留当前进度、现金、持仓和操作记录，下次可继续；暂存期间不能开始新训练。</Typography.Paragraph>
            <Typography.Paragraph type="secondary">卖出结算会将当前持仓按最后已揭示收盘价全部卖出，并按实际收益率结算生涯账户。</Typography.Paragraph>
          </Modal>
        </>
      ) : null}
    </div>
  );
}
