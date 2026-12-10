import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  DatePicker,
  Empty,
  List,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { dailyBrief, errorText } from "../api.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";

const { Text, Title } = Typography;

const TODO_META = {
  critical: { color: "red", label: "严重" },
  warning: { color: "orange", label: "警告" },
  info: { color: "blue", label: "提示" },
};

const PIPELINE_META = {
  done: { color: "success", label: "完成" },
  degraded: { color: "warning", label: "降级" },
  failed: { color: "error", label: "失败" },
  running: { color: "processing", label: "运行中" },
};

function pct(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(digits)}%`;
}

function signedPct(value) {
  const text = pct(value);
  return text === "-" ? text : `${Number(value) > 0 ? "+" : ""}${text}`;
}

// 指数涨跌幅后端已是百分数（4.17 表示 +4.17%），不能再乘 100
function indexPct(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  const number = Number(value);
  return `${number > 0 ? "+" : ""}${number.toFixed(2)}%`;
}

function MarketCard({ market, tradeDate }) {
  const breadth = market?.breadth || {};
  const limits = market?.limit_stats || {};
  return (
    <Card
      title={
        <Space wrap>
          <span>市场一句话</span>
          <Tag>{tradeDate}</Tag>
          {market?.stage ? (
            <Tag color="purple">
              {market.stage}
              {market.trend ? ` · ${market.trend}` : ""}
            </Tag>
          ) : null}
        </Space>
      }
      extra={<Link to="/market">市场分析</Link>}
    >
      <Title level={4} style={{ marginTop: 0, marginBottom: 12 }}>
        {market?.headline || "暂无行情数据"}
      </Title>
      {market?.empty ? (
        <Alert type="warning" showIcon message="最新交易日行情数据未就绪，简报仅含本地记录" />
      ) : null}
      <div className="stat-grid" style={{ marginTop: market?.empty ? 12 : 0 }}>
        {(market?.indexes || []).map((item) => (
          <Card key={item.name} size="small">
            <Statistic
              title={item.name || "指数"}
              value={indexPct(item.pct_change)}
              valueStyle={{ color: Number(item.pct_change) >= 0 ? "#cf1322" : "#3f8600" }}
            />
          </Card>
        ))}
        <Card size="small">
          <Statistic title="上涨 / 下跌" value={`${breadth.up ?? 0} / ${breadth.down ?? 0}`} />
        </Card>
        <Card size="small">
          <Statistic title="涨停 / 炸板" value={`${limits.limit_up ?? 0} / ${limits.limit_break ?? 0}`} />
        </Card>
        <Card size="small">
          <Statistic
            title="情绪温度"
            value={market?.thermometer === null || market?.thermometer === undefined ? "-" : Math.round(market.thermometer)}
          />
        </Card>
      </div>
    </Card>
  );
}

function TodoCard({ todos }) {
  return (
    <Card title="今日待办" extra={<Link to="/alerts">提醒中心</Link>}>
      {todos?.length ? (
        <List
          size="small"
          dataSource={todos}
          renderItem={(item) => {
            const meta = TODO_META[item.severity] || TODO_META.info;
            return (
              <List.Item>
                <Space wrap>
                  <Tag color={meta.color}>{meta.label}</Tag>
                  {item.link ? <Link to={item.link}>{item.text}</Link> : <Text>{item.text}</Text>}
                </Space>
              </List.Item>
            );
          }}
        />
      ) : (
        <Empty description="今日没有待办" />
      )}
    </Card>
  );
}

function HealthCard({ health, portfolios }) {
  const counts = health?.counts || {};
  const healthMap = Object.fromEntries((health?.items || []).map((item) => [item.portfolio_id, item]));
  const rows = (portfolios?.items || []).map((item) => ({
    ...item,
    health: healthMap[item.portfolio_id],
  }));
  const columns = [
    {
      title: "组合",
      dataIndex: "name",
      render: (value, record) => <Link to={`/portfolio?id=${record.portfolio_id}`}>{value}</Link>,
    },
    {
      title: "健康",
      dataIndex: "health",
      width: 90,
      render: (health) =>
        health ? (
          <Tag color={health.status === "alert" ? "error" : health.status === "watch" ? "warning" : "success"}>
            {health.status === "alert" ? "告警" : health.status === "watch" ? "观察" : "健康"}
            {health.score !== null && health.score !== undefined ? ` ${health.score}` : ""}
          </Tag>
        ) : (
          <Text type="secondary">-</Text>
        ),
    },
    {
      title: "日收益",
      dataIndex: "day_return",
      width: 90,
      render: (value) => (
        <Text type={Number(value) >= 0 ? "danger" : "success"}>{signedPct(value)}</Text>
      ),
    },
    {
      title: "回撤",
      dataIndex: "drawdown",
      width: 90,
      render: (value) => <Text type="secondary">{pct(value)}</Text>,
    },
  ];
  return (
    <Card title="组合与策略" extra={<Link to="/portfolio">模拟组合</Link>}>
      <Space wrap size={8} style={{ marginBottom: 12 }}>
        <Tag color="success">健康 {counts.ok ?? 0}</Tag>
        <Tag color="warning">观察 {counts.watch ?? 0}</Tag>
        <Tag color="error">告警 {counts.alert ?? 0}</Tag>
        <Text type="secondary">
          平均日收益 {signedPct(portfolios?.avg_day_return)} · 最差回撤 {pct(portfolios?.worst_drawdown)}
        </Text>
      </Space>
      <Table
        rowKey="portfolio_id"
        size="small"
        dataSource={rows}
        columns={columns}
        pagination={false}
        locale={{ emptyText: <Empty description="暂无启用策略的组合" /> }}
      />
    </Card>
  );
}

function PipelineCard({ pipeline }) {
  const latest = pipeline?.latest;
  const meta = PIPELINE_META[latest?.status] || { color: "default", label: latest?.status || "未运行" };
  return (
    <Card title="任务与数据" extra={<Link to="/tasks">执行中心</Link>}>
      <Space direction="vertical" size={8} style={{ width: "100%" }}>
        {latest ? (
          <Space wrap size={12}>
            <Tag color={meta.color}>{meta.label}</Tag>
            <Text>数据日 {latest.trade_date}</Text>
            <Text type="secondary">
              {latest.finished_at
                ? `完成于 ${dayjs(latest.finished_at).format("MM-DD HH:mm")}`
                : "尚未结束"}
            </Text>
            {pipeline.lag_days > 0 ? <Tag color="orange">落后 {pipeline.lag_days} 个交易日</Tag> : null}
            {pipeline.failed_tasks_24h > 0 ? (
              <Tag color="red">近 24h 失败任务 {pipeline.failed_tasks_24h}</Tag>
            ) : null}
          </Space>
        ) : (
          <Text type="secondary">还没有日终链路运行记录</Text>
        )}
        {latest?.error ? <Alert type="error" showIcon message={latest.error} /> : null}
        {pipeline?.warn_steps?.length ? (
          <Space wrap size={4}>
            <Text type="secondary">带警告步骤：</Text>
            {pipeline.warn_steps.map((name) => (
              <Tag key={name} color="orange">
                {name}
              </Tag>
            ))}
          </Space>
        ) : null}
        {pipeline?.failed_steps?.length ? (
          <Space wrap size={4}>
            <Text type="secondary">失败步骤：</Text>
            {pipeline.failed_steps.map((name) => (
              <Tag key={name} color="red">
                {name}
              </Tag>
            ))}
          </Space>
        ) : null}
      </Space>
    </Card>
  );
}

export default function BriefPage() {
  const { tradeDate, setTradeDate, error: calendarError } = useLatestTradeDate(undefined, {
    dataOnly: true,
  });
  const [brief, setBrief] = useState(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    if (!tradeDate) return;
    setLoading(true);
    try {
      setBrief(await dailyBrief(tradeDate.format("YYYY-MM-DD")));
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setLoading(false);
    }
  }, [tradeDate]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <div className="page-stack" style={{ opacity: loading ? 0.6 : 1 }}>
      <Card>
        <Space wrap size={12}>
          <Title level={4} style={{ margin: 0 }}>
            每日简报
          </Title>
          <DatePicker
            value={tradeDate}
            onChange={(value) => value && setTradeDate(value)}
            allowClear={false}
            placeholder="选择交易日"
          />
          {brief ? <Text type="secondary">生成于 {dayjs(brief.generated_at).format("MM-DD HH:mm")}</Text> : null}
          <Button icon={<ReloadOutlined />} onClick={load}>
            刷新
          </Button>
        </Space>
        {calendarError ? (
          <Alert
            type="warning"
            showIcon
            style={{ marginTop: 12 }}
            message={`最近交易日加载失败：${calendarError}`}
          />
        ) : null}
      </Card>
      {brief ? (
        <>
          <MarketCard market={brief.market} tradeDate={brief.trade_date} />
          <div className="brief-grid">
            <TodoCard todos={brief.todos} />
            <HealthCard health={brief.health} portfolios={brief.portfolios} />
          </div>
          <PipelineCard pipeline={brief.pipeline} />
        </>
      ) : (
        <Card loading={loading} />
      )}
    </div>
  );
}
