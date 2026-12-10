import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert, Button, Card, Checkbox, Col, Descriptions, Dropdown, Empty, Modal, Progress, Radio, Row,
  Space, Spin, Statistic, Table, Tag, Typography,
} from "antd";
import { CheckCircleOutlined, FullscreenExitOutlined, FullscreenOutlined, PauseCircleOutlined, PlayCircleOutlined } from "@ant-design/icons";
import { api, errorText } from "../api.js";
import StockLink from "../components/StockLink.jsx";
import EChart from "../components/EChart.jsx";
import { buildIntradayOption } from "../components/intraday.js";
import { isMinutePeriod } from "../components/useStockKline.js";
import MaSettingsButton from "../components/MaSettingsButton.jsx";
import useMaWindows from "../hooks/useMaWindows.js";
import { maWindowsParam } from "../maWindows.js";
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

// 与后端买入费用口径一致（佣金 0.03% 最低 5 元、沪市过户费 0.002%），仅用于前端预估。
export function estimateBuyCost(symbol, price, quantity = 100) {
  const amount = Number(price) * quantity;
  if (!Number.isFinite(amount) || amount <= 0) return null;
  const commission = Math.max(amount * 0.0003, 5);
  const transferFee = String(symbol || "").toUpperCase().endsWith("SH") ? amount * 0.00002 : 0;
  return amount + commission + transferFee;
}

export function maxAffordableBuyQuantity(symbol, cash, price) {
  const unit = Number(price) * 100;
  if (!Number.isFinite(unit) || unit <= 0) return 0;
  let quantity = Math.floor(Number(cash) / unit) * 100;
  while (quantity >= 100) {
    const cost = estimateBuyCost(symbol, price, quantity);
    if (cost !== null && cost <= Number(cash)) return quantity;
    quantity -= 100;
  }
  return 0;
}

export function insufficientFundsText(session) {
  const account = session?.account;
  if (!account) return "";
  const price = account.last_price;
  // 活跃训练不下发真实代码，按沪市口径估算只会略高，不会低估成本。
  const cost = estimateBuyCost(session.identity?.symbol || "SH", price, 100);
  if (cost === null) return "";
  return `可用现金 ${money(account.cash)} 元，按当前收盘价 ${number(price)} 元买入 100 股约需 ${money(cost)} 元（含佣金），资金不足`;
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
  const result = {
    ...toSequentialChartData(bar),
    timestamp: Number.isInteger(bar.cursor) ? bar.cursor + 1 : bar.seq,
  };
  Object.entries(bar.ma || {}).forEach(([window, value]) => {
    if (Number.isInteger(Number(window))) result[`ma${window}`] = value;
  });
  return result;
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

export function buildTrainingTooltip({ current, prev, latestClose }) {
  const rows = buildCandleTooltip({ current, prev });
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

// 图表数据批次：只随「会话 / 后端确认的周期 / 加载批次」变化。
// 关键：必须用 session.period（与 bars 同一次响应返回），不能用本地 period state ——
// 本地 period 在切换周期的那次渲染就已经变了，新周期 bars 还在异步请求中，
// 会先用旧日 K bars 执行 applyNewData，随后新 bars 到达却不再触发全量重载。
export function trainingDataVersion(session, viewEpoch = 0) {
  return `${session?.session_id || "none"}-${session?.period || "none"}-${viewEpoch}`;
}

// 只有同会话、同（后端确认）周期且新增了 K 线时才走增量追加；跨周期一律交给全量重载，
// 避免买卖点 markers 按旧周期数组算下标、却画在新周期数据上造成漂移。
export function shouldAppendIncrement(current, payload) {
  return Boolean(
    payload?.session_id === current?.session_id
    && payload?.period === current?.period
    && Array.isArray(payload?.bars)
    && Array.isArray(current?.bars)
    && payload.bars.length > current.bars.length,
  );
}

export function submitTrainingAction(
  client, sessionId, action, expectedRevision, period, position, maWindows,
) {
  const url = `/api/kline-training/sessions/${sessionId}/actions`;
  const body = {
    action,
    expected_revision: expectedRevision,
    ...(period ? { period } : {}),
    ...(position && position !== "full" ? { position } : {}),
  };
  if (!maWindows) return client.post(url, body);
  return client.post(url, body, { ma: maWindowsParam(maWindows) });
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
    <div className="account-stats">
      <Row gutter={[12, 12]}>
        {items.map(([title, value, style]) => (
          <Col key={title} xs={12} sm={8} lg={4} flex="auto">
            <Statistic title={title} value={value} valueStyle={{ fontSize: 20, ...style }} />
          </Col>
        ))}
      </Row>
    </div>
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
  const [createSeconds, setCreateSeconds] = useState(0);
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
  useEffect(() => {
    if (!creating) { setCreateSeconds(0); return undefined; }
    const timer = window.setInterval(() => setCreateSeconds((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [creating]);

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
    { title: "股票", dataIndex: "identity", render: (value) => value ? <StockLink symbol={value.symbol} name={value.name} /> : "双盲隐藏" },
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
    <div className="page-stack training-index-page">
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
            message={`正在准备真实历史分钟数据（已等待 ${createSeconds} 秒）：新股票首次需下载并逐日校验，约 10 秒；准备过的股票会直接命中缓存。`}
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
        <Table rowKey="session_id" columns={historyColumns} dataSource={history} loading={historyLoading} pagination={{ defaultPageSize: 10, hideOnSinglePage: true }} locale={{ emptyText: "暂无训练记录，点击“开始新训练”创建第一局" }} scroll={{ x: 1400 }} size="small" />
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
  // 训练结束时弹出本次总结，关闭后再进入只读回放。
  const [summaryOpen, setSummaryOpen] = useState(false);
  const [summarySession, setSummarySession] = useState(null);
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState("");
  const [indicators, setIndicators] = useState(DEFAULT_INDICATORS);
  const [maWindows, setMaWindows] = useMaWindows();
  const [collapsed, setCollapsed] = useState({});
  const [chips, setChips] = useState(null);
  const [chipLoading, setChipLoading] = useState(false);
  // 每次操作只把新揭示的 K 线增量追加到图表，避免 revision 变化触发全量重载。
  const [increment, setIncrement] = useState(null);
  const pendingRef = useRef(false);
  const sessionRequestRef = useRef(0);
  // 每次 loadSession 成功（新会话 / 切换周期 / 409 重载）递增，作为图表全量重载批次号。
  const [sessionView, setSessionView] = useState(0);
  const sessionViewRef = useRef(0);
  const contextVersionRef = useRef(0);
  const chipCacheRef = useRef(new Map());
  const chipRequestRef = useRef(0);
  const chipTimerRef = useRef(null);
  const chipKeyRef = useRef(null);
  // 专注模式：铺满视口的训练布局，只保留图表与操作栏；尽力申请浏览器全屏，失败仍保留布局。
  const [focus, setFocus] = useState(false);
  const [focusViewportHeight, setFocusViewportHeight] = useState(() => window.innerHeight);
  const focusRootRef = useRef(null);
  const exitFocus = useCallback(() => {
    setFocus(false);
    if (!document.fullscreenElement) return;
    const result = document.exitFullscreen?.();
    result?.catch?.(() => {});
  }, []);
  const enterFocus = useCallback(() => {
    setFocus(true);
    // antd 弹层挂在 body 上，全屏根元素必须是 documentElement，否则画图菜单在全屏里不可见。
    const element = document.documentElement;
    if (!element?.requestFullscreen) return;
    try {
      const result = element.requestFullscreen();
      result?.catch?.(() => {});
    } catch {
      // 桌面壳/嵌入浏览器可能拒绝全屏，此时仅用固定定位铺满视口。
    }
  }, []);
  useEffect(() => {
    const handleFullscreenChange = () => {
      if (!document.fullscreenElement) setFocus(false);
    };
    document.addEventListener("fullscreenchange", handleFullscreenChange);
    return () => document.removeEventListener("fullscreenchange", handleFullscreenChange);
  }, []);
  useEffect(() => {
    if (!focus) return undefined;
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const handleResize = () => setFocusViewportHeight(window.innerHeight);
    const handleKeyDown = (event) => {
      if (event.key === "Escape") exitFocus();
    };
    handleResize();
    window.addEventListener("resize", handleResize);
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      document.body.style.overflow = previousOverflow;
      window.removeEventListener("resize", handleResize);
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [focus, exitFocus]);

  // 训练画线：按会话 + 周期保存，回放读取同一 scope；与个股划线互不加载。
  const [sessionDrawings, setSessionDrawings] = useState({ scope: null, items: null });
  const trainingDrawingScope = sessionId ? `training|${sessionId}|${period}` : "";
  useEffect(() => {
    if (!sessionId) return undefined;
    let cancelled = false;
    setSessionDrawings({ scope: null, items: null });
    api.get(`/api/kline-training/sessions/${sessionId}/drawings`, { period })
      .then((payload) => {
        if (!cancelled) {
          setSessionDrawings({ scope: trainingDrawingScope, items: payload?.drawings || [] });
        }
      })
      .catch(() => {
        if (!cancelled) setSessionDrawings({ scope: trainingDrawingScope, items: [] });
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId, period, trainingDrawingScope]);

  const saveSessionDrawings = useCallback(
    (items) => {
      api.put(
        `/api/kline-training/sessions/${sessionId}/drawings`,
        { drawings: items },
        { period },
      ).catch(() => {});
    },
    [sessionId, period],
  );

  const loadSession = useCallback(async (id, requestedPeriod) => {
    const requestId = ++sessionRequestRef.current;
    setLoading(true);
    try {
      const payload = await api.get(`/api/kline-training/sessions/${id}`, {
        period: requestedPeriod,
        ma: maWindowsParam(maWindows),
      });
      if (requestId !== sessionRequestRef.current) return null;
      setSession(payload);
      sessionViewRef.current += 1;
      setSessionView(sessionViewRef.current);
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
  }, [navigate, replay, maWindows]);

  useEffect(() => {
    contextVersionRef.current += 1;
    setError("");
    setSession((current) => current?.session_id === sessionId ? current : null);
    setContextBars([]);
    setIncrement(null);
    loadSession(sessionId, period);
  }, [sessionId, period, loadSession]);

  const acceptFinished = (payload) => {
    // 同一会话/同一（后端确认）周期内的操作只揭示新 K 线，走增量追加；
    // 切会话或周期时 dataVersion 变化，交给全量 applyNewData，保证 bars 与 markers 同源。
    if (shouldAppendIncrement(session, payload)) {
      const fresh = payload.bars.slice(session.bars.length).map(toTrainingChartData);
      setIncrement(fresh);
    } else {
      setIncrement(null);
    }
    setSession(payload);
    if (payload.period !== period) setPeriod(payload.period);
    if (payload.status === "finished") {
      // 先弹本次总结；用户关闭后再进入只读回放，避免总结一闪而过。
      setSummarySession(payload);
      setSummaryOpen(true);
    }
  };
  const closeSummary = () => {
    setSummaryOpen(false);
    const id = summarySession?.session_id;
    setSummarySession(null);
    if (id) navigate(`/kline-training/replay/${id}`, { replace: true });
  };
  const act = async (action, position = "full") => {
    if (replay || !session || pendingRef.current || loading || trainingActionDisabled(session, action, false)) return;
    if (action === "buy" && Number(session.account.last_price) > 0 && maxAffordableBuyQuantity(
      session.identity?.symbol || "", session.account.cash, session.account.last_price,
    ) < 100) {
      setError(insufficientFundsText(session) || "可用资金不足买入 100 股");
      return;
    }
    pendingRef.current = true;
    setPending(true);
    setError("");
    // 用后端确认的周期提交：切换周期未完成时不会拿新 period 对旧 bars 操作。
    const activePeriod = session.period || period;
    try {
      acceptFinished(await submitTrainingAction(
        api, session.session_id, action, session.revision, activePeriod, position, maWindows,
      ));
    }
    catch (err) {
      setError(errorText(err));
      if (err?.status === 409) await loadSession(session.session_id, activePeriod);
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
      const activePeriod = session.period || period;
      const payload = await api.post(`/api/kline-training/sessions/${session.session_id}/finish`, {
        expected_revision: session.revision, period: activePeriod,
      }, { ma: maWindowsParam(maWindows) });
      setFinishOpen(false);
      acceptFinished(payload);
    } catch (err) {
      setError(errorText(err));
      if (err?.status === 409) await loadSession(session.session_id, activePeriod);
    } finally { pendingRef.current = false; setPending(false); }
  };
  const stash = () => {
    if (pendingRef.current) return;
    setFinishOpen(false);
    navigate("/kline-training");
  };
  // 总结弹窗与结束页共用：沿用本局天数，初始资金取后端创建时的生涯余额。
  const startNextRound = async () => {
    if (!session || pendingRef.current || starting) return;
    pendingRef.current = true;
    setStarting(true);
    setError("");
    try {
      const payload = await api.post(
        "/api/kline-training/sessions",
        { total_bars: session.total_bars },
        { ma: maWindowsParam(maWindows) },
      );
      setSummaryOpen(false);
      setSummarySession(null);
      setFinishOpen(false);
      navigate(`/kline-training/${payload.session_id}`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      pendingRef.current = false;
      setStarting(false);
    }
  };

  const loadData = useCallback(async ({ direction, cursor }) => {
    if (!session?.has_context || (direction === "after" && !replay)) {
      return { bars: [], has_more_before: false, has_more_after: false };
    }
    const contextVersion = contextVersionRef.current;
    try {
      const page = await api.get(`/api/kline-training/sessions/${session.session_id}/bars`, {
        cursor, direction, limit: 80, period: session.period || period,
        ma: maWindowsParam(maWindows),
      });
      if (contextVersion === contextVersionRef.current) {
        setContextBars((current) => mergeTrainingBars(current, page.bars));
      }
      return { ...page, bars: page.bars.map(toTrainingChartData) };
    } catch (err) {
      if (contextVersion === contextVersionRef.current) setError(errorText(err));
      throw err;
    }
  }, [session?.session_id, session?.has_context, session?.period, replay, maWindows]);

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
  }, [sessionId, session?.session_id, period]);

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
  const positionCost = useMemo(() => {
    const avgCost = session?.account?.avg_cost;
    return Number.isFinite(Number(avgCost)) && Number(avgCost) > 0 ? Number(avgCost) : null;
  }, [session?.account?.avg_cost]);
  const intradayOption = useMemo(
    () => buildIntradayOption(session?.bars || [], null, positionCost),
    [session?.bars, positionCost],
  );
  const readOnly = replay || session?.status === "finished";
  const priceKnown = Number(session?.account?.last_price) > 0;
  const maxBuyQuantity = session
    ? maxAffordableBuyQuantity(session.identity?.symbol || "", session.account.cash, session.account.last_price)
    : 0;
  // 收盘价未知时无法预估成本，交给后端校验，避免误禁用买入。
  const canBuy = !priceKnown || maxBuyQuantity >= 100;
  // 切换周期加载新 bars 期间禁用操作与周期切换，避免用旧图表数据提交。
  const actionBusy = pending || loading;
  // 图表数据批次用「会话 + 后端确认周期 + loadSession 批次」：
  // 操作推进（revision+1）不触发全量 applyNewData；切换周期时只在新的 bars 真正到达后才变，
  // 保证 applyNewData 与 markers/boundaries 用同一份 bars，买卖点不会在周期来回切换后漂移。
  const chartDataVersion = trainingDataVersion(session, sessionView);
  const trainingProp = useMemo(() => (session ? {
    currentIndex: session.current_index,
    status: session.status,
    initialVisibleBars: session.initial_visible_bars,
  } : null), [session?.current_index, session?.status, session?.initial_visible_bars, Boolean(session)]);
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
  const minuteChart = isMinutePeriod(session?.period || period);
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
          disabled={actionBusy}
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
          disabled={actionBusy}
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
    <div className={`page-stack training-session-page${focus ? " training-focus" : ""}`} ref={focusRootRef}>
      <Card className="hide-in-focus">
        <div className="section-title">
          <Space direction="vertical" size={2}>
            <Typography.Title level={4} style={{ margin: 0 }}>{readOnly ? "K 线训练只读回溯" : "K 线双盲训练操作"}</Typography.Title>
            <Typography.Text type="secondary">{readOnly ? "仅查看冻结历史、模拟边界、买卖点与成绩，不允许交易操作。" : "可向前滑动加载训练前历史；未来行情、股票身份与真实日期保持隐藏。"}</Typography.Text>
          </Space>
          <Space wrap>
            {session?.status === "finished" ? (
              <Button type="primary" icon={<PlayCircleOutlined />} loading={starting} onClick={startNextRound}>开启下一局</Button>
            ) : null}
            {session ? <Button icon={<FullscreenOutlined />} onClick={enterFocus}>专注模式</Button> : null}
            <Button onClick={() => navigate("/kline-training")}>训练记录</Button>
          </Space>
        </div>
      </Card>
      {error ? <Alert type="error" showIcon closable message={error} onClose={() => setError("")} /> : null}
      {!session && loading ? <Card><Spin style={{ display: "block", padding: 80, textAlign: "center" }} /></Card> : null}
      {session ? (
        <>
          <div className="focus-only training-focus-bar">
            <Space wrap size={12}>
              <Tag color={session.status === "active" ? "processing" : "success"}>专注模式 · {session.status === "active" ? "训练中" : "只读回溯"}</Tag>
              {session.identity ? (
                <Tag color="blue">{`${session.identity.name}（${session.identity.symbol}）`}</Tag>
              ) : null}
              <Typography.Text strong>{`第 ${session.visible_count} / ${session.total_bars} 个交易日`}</Typography.Text>
              <Tag>{PERIOD_TEXT[session.period]}</Tag>
              {!readOnly ? <Button size="small" danger onClick={finish} disabled={pending}>提前结束</Button> : null}
            </Space>
            <Button size="small" icon={<FullscreenExitOutlined />} onClick={exitFocus}>退出专注（Esc）</Button>
          </div>
          <Card className="hide-in-focus">
            <Space direction="vertical" size={12} style={{ width: "100%" }}>
              <div className="section-title">
                <Space><Tag color={session.status === "active" ? "processing" : "success"}>{session.status === "active" ? "训练中" : "只读回溯"}</Tag><Tag>{PERIOD_TEXT[session.period]}</Tag><Typography.Text strong>{session.period_mode === "switchable" ? `训练进度：第 ${session.visible_count} / ${session.total_bars} 个交易日` : `已显示 ${session.visible_count} / ${session.total_bars} 根训练 K 线`}</Typography.Text></Space>
                <Space wrap>
                  {!readOnly ? <Button danger onClick={finish} disabled={pending}>提前结束</Button> : null}
                </Space>
              </div>
              <Progress percent={Number((session.visible_count / session.total_bars * 100).toFixed(1))} />
              <Typography.Text type="secondary">{session.period_mode === "switchable" ? "初始资金为创建时生涯余额 · 当前已揭示 K 线收盘成交 · 操作后推进 · 多周期共享账户与日线进度" : "初始资金为创建时生涯余额 · 当前 K 线收盘成交 · 可选仓位买卖 · 结束持仓按收盘价被动卖出"}</Typography.Text>
              {session.status === "active" && session.next_available?.[session.period] === false ? <Alert type="warning" showIcon message={isV5 && !BASE_PERIODS.includes(session.period) ? "已到最后一根可见分钟 K 线，请切换其他周期或提前结束" : "当前周期已无后续可揭示的 K 线，请切换其他周期或提前结束"} /> : null}
            </Space>
          </Card>
          {session.status === "finished" ? <div className="hide-in-focus"><ResultPanel session={session} /></div> : null}
          <Card
            className="training-chart-card"
            title={readOnly ? "训练回溯图表" : "双盲训练图表"}
            extra={(
              <Space wrap>
                <Checkbox.Group
                  options={INDICATOR_OPTIONS.map((item) => ({ ...item, disabled: period === "intraday" }))}
                  value={Object.keys(indicators).filter((key) => indicators[key])}
                  onChange={(values) => setIndicators(Object.fromEntries(INDICATOR_OPTIONS.map((item) => [item.value, values.includes(item.value)])))}
                />
                {period === "intraday" ? null : (
                  <MaSettingsButton value={maWindows} onChange={setMaWindows} />
                )}
              </Space>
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
                  ? <EChart option={intradayOption} height={focus ? Math.max(360, focusViewportHeight - 300) : 410} />
                  : <Empty description="当前训练日暂无分时数据" />}
              </>
            ) : (
              <KLineChartView
                bars={chartBars}
                indicators={indicators}
                collapsed={collapsed}
                onCollapsedChange={setCollapsed}
                loading={loading}
                dataVersion={chartDataVersion}
                increment={increment}
                formatTime={(timestamp) => formatTrainingChartTime(timestamp, chartBars, minuteChart)}
                formatTooltip={(args) => buildTrainingTooltip({ ...args, latestClose: session.bars.at(-1)?.close })}
                markers={session.actions}
                loadData={loadData}
                training={trainingProp}
                fitTrainingRange={replay}
                positionCost={positionCost}
                showCostSegments={replay}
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
                maWindows={maWindows}
                enableDrawing
                drawingScope={trainingDrawingScope}
                savedDrawings={sessionDrawings.items}
                savedDrawingsScope={sessionDrawings.scope}
                onDrawingsChange={saveSessionDrawings}
                fillHeight={focus}
              />
            )}
          </Card>
          <Card className="training-account-card" title="训练账户">
            <AccountPanel account={session.account} />
            <Space wrap size={16} className="focus-only focus-account-strip">
              <Typography.Text type="secondary">现金 {money(session.account.cash)}</Typography.Text>
              <Typography.Text type="secondary">持仓 {session.account.quantity} 股</Typography.Text>
              <Typography.Text type="secondary">
                浮盈 <span style={valueColor(session.account.floating_pnl)}>{money(session.account.floating_pnl)}</span>
              </Typography.Text>
              <Typography.Text type="secondary">
                权益 {money(session.account.total_equity)}（{trainingReturnText(session.account.training_return_pct)}）
              </Typography.Text>
              <Typography.Text type="secondary">仓位 {number(session.account.position_pct)}%</Typography.Text>
            </Space>
            {!readOnly ? (
              <>
                <Typography.Paragraph className="account-hint" type="secondary" style={{ marginTop: 20, marginBottom: 8 }}>
                  点击买卖按钮选择仓位；快捷键：B/S 全仓买卖 · Shift+B/S 半仓买卖 · Enter 观望；输入框内不生效
                </Typography.Paragraph>
                {priceKnown ? (
                  canBuy ? (
                    <Typography.Paragraph className="account-hint" type="secondary" style={{ marginBottom: 8 }}>
                      可用现金 {money(session.account.cash)} 元，按当前收盘价最多可买 {maxBuyQuantity} 股
                    </Typography.Paragraph>
                  ) : (
                    <Alert
                      type="warning"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message={insufficientFundsText(session)}
                    />
                  )
                ) : null}
                <Space size="large" wrap>
                  <Dropdown
                    trigger={["click"]}
                    placement="top"
                    disabled={trainingActionDisabled(session, "buy", actionBusy) || !canBuy}
                    menu={{ items: buildPositionItems("buy"), onClick: ({ key }) => act("buy", key) }}
                  >
                    <Button type="primary" danger disabled={trainingActionDisabled(session, "buy", actionBusy) || !canBuy}>买入（B）</Button>
                  </Dropdown>
                  <Dropdown
                    trigger={["click"]}
                    placement="top"
                    disabled={trainingActionDisabled(session, "sell", actionBusy)}
                    menu={{ items: buildPositionItems("sell", session.account.quantity), onClick: ({ key }) => act("sell", key) }}
                  >
                    <Button style={{ color: "#159a75", borderColor: "#159a75" }} disabled={trainingActionDisabled(session, "sell", actionBusy)}>卖出（S）</Button>
                  </Dropdown>
                  <Button icon={<PauseCircleOutlined />} disabled={trainingActionDisabled(session, "hold", actionBusy)} onClick={() => act("hold")}>观望（Enter）</Button>
                  {pending ? <Typography.Text type="secondary">操作提交中，请勿重复点击</Typography.Text> : null}
                </Space>
              </>
            ) : <Tag icon={<CheckCircleOutlined />} color="success" style={{ marginTop: 20 }}>只读模式，无交易操作</Tag>}
          </Card>
          <Card className="hide-in-focus" title="操作明细">
            <Table rowKey={(item) => item.action_seq ?? `${item.decision_index}-${item.action}-${item.forced}`} columns={actionColumns} dataSource={session.actions} pagination={{ defaultPageSize: 10, hideOnSinglePage: true }} locale={{ emptyText: <Empty description="暂无操作，可选择买入或观望开始推进" /> }} scroll={{ x: 950 }} size="small" />
          </Card>
          <Modal
            title="本次训练总结"
            open={summaryOpen}
            onCancel={() => { if (!starting) closeSummary(); }}
            width={980}
            footer={[
              <Button key="next" type="primary" icon={<PlayCircleOutlined />} loading={starting} onClick={startNextRound}>开启下一局</Button>,
              <Button key="replay" disabled={starting} onClick={closeSummary}>查看完整回放</Button>,
            ]}
          >
            {starting ? <Alert type="info" showIcon style={{ marginBottom: 16 }} message="正在准备下一局：已准备过的股票直接命中缓存，新股票首次需下载校验约 10 秒。" /> : null}
            {summarySession ? <ResultPanel session={summarySession} /> : null}
          </Modal>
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
