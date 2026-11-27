import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Checkbox,
  DatePicker,
  Descriptions,
  Dropdown,
  Empty,
  Radio,
  Segmented,
  Space,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import { api, errorText, socialStockPosts } from "../api.js";
import EChart from "../components/EChart.jsx";
import StockKLineChart from "../components/StockKLineChart.jsx";
import StockSearch from "../components/StockSearch.jsx";
import { isMinutePeriod, MINUTE_PERIODS } from "../components/useStockKline.js";
import { buildIntradayOption } from "../components/intraday.js";

export { buildIntradayOption } from "../components/intraday.js";

const UP = "#d9363e";
const DOWN = "#159a75";

function num(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return Number(value).toFixed(digits);
}

function signed(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(digits)}`;
}

function money(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  const number = Number(value);
  const abs = Math.abs(number);
  if (abs >= 1e12) return `${num(number / 1e12)} 万亿`;
  if (abs >= 1e8) return `${num(number / 1e8)} 亿`;
  if (abs >= 1e4) return `${num(number / 1e4)} 万`;
  return num(number);
}

function percent(value, fractional = false) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "-";
  return `${num(Number(value) * (fractional ? 100 : 1))}%`;
}

function color(value) {
  return Number(value) >= 0 ? UP : DOWN;
}

export function IntradayChart({ payload, loading, error }) {
  const points = payload?.points || [];
  const option = useMemo(
    () => buildIntradayOption(points, payload?.previous_close),
    [points, payload?.previous_close]
  );
  const latest = points[points.length - 1];
  const previousClose = Number(payload?.previous_close);
  const latestClose = Number(latest?.close);
  const latestChange = latest?.close !== null && latest?.close !== undefined
    && Number.isFinite(latestClose) && Number.isFinite(previousClose) && previousClose > 0
    ? (latestClose / previousClose - 1) * 100
    : null;
  const latestColor = latestChange === null ? undefined : color(latestChange);

  if (loading) return <Card loading />;
  if (error) return <Alert type="error" showIcon message={`分时加载失败：${error}`} />;
  return (
    <>
      {payload?.warning ? (
        <Alert type="warning" showIcon message={payload.warning} style={{ marginBottom: 12 }} />
      ) : null}
      {points.length ? (
        <>
          <Alert
            type="info"
            showIcon
            message={`展示最近有分钟数据的 ${payload.trade_date}，来源 ${payload.source}；不是实时行情。`}
            style={{ marginBottom: 12 }}
          />
          <Space size={24} wrap style={{ marginBottom: 8 }}>
            <Typography.Text>
              最新价：<Typography.Text strong style={{ color: latestColor }}>{num(latest?.close)}</Typography.Text>
            </Typography.Text>
            <Typography.Text>
              最新涨跌幅：<Typography.Text strong style={{ color: latestColor }}>
                {latestChange === null ? "-" : `${signed(latestChange)}%`}
              </Typography.Text>
            </Typography.Text>
          </Space>
          <EChart option={option} height={410} />
        </>
      ) : <Empty description="暂无分时数据，请先补数或稍后再试" />}
    </>
  );
}

export function crosshairTradeDate(crosshair) {
  const bar = crosshair?.kLineData;
  if (bar?.date) return bar.date;
  return bar?.datetime ? String(bar.datetime).slice(0, 10) : null;
}

function FundFlowChart({ payload }) {
  const items = payload?.items || [];
  const option = useMemo(
    () => ({
      animation: false,
      tooltip: { trigger: "axis" },
      grid: { left: 62, right: 24, top: 30, bottom: 52 },
      xAxis: { type: "category", data: items.map((item) => item.trade_date.slice(5)) },
      yAxis: { type: "value", name: "主力净流入(亿元)", splitLine: { lineStyle: { color: "#eef1f6" } } },
      dataZoom: [{ type: "inside" }],
      series: [
        {
          name: "主力净流入",
          type: "bar",
          data: items.map((item) => ({
            value: item.main_net_amount === null ? null : Number(item.main_net_amount) / 1e8,
            itemStyle: { color: color(item.main_net_amount) },
          })),
        },
      ],
    }),
    [items]
  );
  return (
    <>
      <Alert type="info" showIcon message="仅展示现有主力净流入口径，不包含大单或超大单分档。" />
      {items.length ? <EChart option={option} height={360} /> : <Empty description="暂无资金流数据" />}
    </>
  );
}

export function FinancialPanel({ payload }) {
  const reports = payload?.reports || [];
  const profile = payload?.profile || {};
  const sectors = payload?.sectors || {};
  const company = payload?.company;
  const warnings = payload?.warnings || [];
  const industry = sectors.sw_industry;
  const concepts = Array.isArray(sectors.concepts) ? sectors.concepts : [];
  const latest = payload?.latest;
  const field = (value) => value === null || value === undefined || value === "" ? "-" : value;
  const option = useMemo(
    () => ({
      animation: false,
      tooltip: { trigger: "axis" },
      legend: { top: 0 },
      grid: { left: 66, right: 66, top: 44, bottom: 48 },
      xAxis: { type: "category", data: reports.map((item) => item.report_period) },
      yAxis: [
        { type: "value", name: "金额(亿元)", splitLine: { lineStyle: { color: "#eef1f6" } } },
        { type: "value", name: "比率(%)" },
      ],
      series: [
        { name: "营收", type: "bar", data: reports.map((item) => item.revenue === null ? null : Number(item.revenue) / 1e8) },
        { name: "净利润", type: "bar", data: reports.map((item) => item.net_profit === null ? null : Number(item.net_profit) / 1e8) },
        { name: "ROE", type: "line", yAxisIndex: 1, data: reports.map((item) => item.roe === null ? null : Number(item.roe) * 100) },
        { name: "利润同比", type: "line", yAxisIndex: 1, data: reports.map((item) => item.yoy_profit === null ? null : Number(item.yoy_profit) * 100) },
      ],
    }),
    [reports]
  );
  const columns = [
    { title: "报告期", dataIndex: "report_period", fixed: "left", width: 90 },
    { title: "营收", dataIndex: "revenue", render: money, width: 120 },
    { title: "净利润", dataIndex: "net_profit", render: money, width: 120 },
    { title: "总资产", dataIndex: "total_assets", render: money, width: 130 },
    { title: "总负债", dataIndex: "total_liab", render: money, width: 130 },
    { title: "ROE", dataIndex: "roe", render: (value) => percent(value, true), width: 90 },
    { title: "利润同比", dataIndex: "yoy_profit", render: (value) => percent(value, true), width: 100 },
    { title: "公告日", dataIndex: "announce_date", width: 110 },
  ];
  return (
    <>
      <Descriptions bordered size="small" column={{ xs: 1, sm: 2, md: 4 }}>
        <Descriptions.Item label="股票">{profile.name} {profile.symbol}</Descriptions.Item>
        <Descriptions.Item label="交易所">{profile.exchange || "-"}</Descriptions.Item>
        <Descriptions.Item label="板块">{profile.board || "-"}</Descriptions.Item>
        <Descriptions.Item label="上市日期">{profile.list_date || "-"}</Descriptions.Item>
      </Descriptions>
      {warnings.length ? (
        <Alert
          type="warning"
          showIcon
          message="部分资料加载失败"
          description={warnings.join("；")}
          style={{ marginTop: 16 }}
        />
      ) : null}

      <Typography.Title level={5} style={{ marginTop: 20 }}>板块归属</Typography.Title>
      <Descriptions bordered size="small" column={{ xs: 1, sm: 2, md: 3 }}>
        <Descriptions.Item label="市场板块">{field(sectors.market_board)}</Descriptions.Item>
        <Descriptions.Item label="申万行业">
          {industry
            ? `${field(industry.name)}${industry.parent_name ? `（${industry.parent_name}）` : ""}${industry.code ? ` ${industry.code}` : ""}`
            : "-"}
        </Descriptions.Item>
        <Descriptions.Item label="东财行业">
          {sectors.em_industry
            ? `${field(sectors.em_industry.name)}${sectors.em_industry.code ? ` ${sectors.em_industry.code}` : ""}`
            : "-"}
        </Descriptions.Item>
        <Descriptions.Item label="申万计入日期">{industry ? field(industry.effective_date) : "-"}</Descriptions.Item>
        <Descriptions.Item label="东财快照日期">{sectors.em_industry ? field(sectors.em_industry.snap_date) : "-"}</Descriptions.Item>
        <Descriptions.Item label="概念快照日期">{field(sectors.concept_snap_date)}</Descriptions.Item>
      </Descriptions>
      <div style={{ marginTop: 12 }}>
        <Typography.Text strong>概念板块（{concepts.length}）</Typography.Text>
        <div style={{ marginTop: 8 }}>
          {concepts.length ? (
            <Space wrap size={[8, 8]}>
              {concepts.map((concept) => <Tag key={concept} color="blue">{concept}</Tag>)}
            </Space>
          ) : <Typography.Text type="secondary">暂无概念板块数据</Typography.Text>}
        </div>
      </div>

      <Typography.Title level={5} style={{ marginTop: 20 }}>公司资料</Typography.Title>
      {company ? (
        <>
          <Descriptions bordered size="small" column={{ xs: 1, sm: 2, md: 3 }}>
            <Descriptions.Item label="公司全称" span={2}>{field(company.full_name)}</Descriptions.Item>
            <Descriptions.Item label="法人代表">{field(company.legal_representative)}</Descriptions.Item>
            <Descriptions.Item label="董事长">{field(company.chairman)}</Descriptions.Item>
            <Descriptions.Item label="总经理">{field(company.general_manager)}</Descriptions.Item>
            <Descriptions.Item label="董秘">{field(company.secretary)}</Descriptions.Item>
            <Descriptions.Item label="电话">{field(company.phone)}</Descriptions.Item>
            <Descriptions.Item label="邮箱">{field(company.email)}</Descriptions.Item>
            <Descriptions.Item label="官网">{field(company.website)}</Descriptions.Item>
            <Descriptions.Item label="注册地址" span={2}>{field(company.registered_address)}</Descriptions.Item>
            <Descriptions.Item label="资料来源">{field(company.source)}</Descriptions.Item>
            <Descriptions.Item label="更新时间" span={2}>{field(company.fetched_at)}</Descriptions.Item>
          </Descriptions>
          <div style={{ marginTop: 16 }}>
            {[
              ["主营业务", "main_business"],
              ["经营范围", "business_scope"],
              ["公司简介", "introduction"],
            ].map(([label, key]) => (
              <div key={key} style={{ marginBottom: 16 }}>
                <Typography.Text strong>{label}</Typography.Text>
                <Typography.Paragraph
                  ellipsis={{ rows: 3, expandable: true, symbol: "展开" }}
                  style={{ marginTop: 4, marginBottom: 0, whiteSpace: "pre-wrap" }}
                >
                  {field(company[key])}
                </Typography.Paragraph>
              </div>
            ))}
          </div>
        </>
      ) : <Empty description="暂无公司资料" />}

      {latest ? (
        <div className="stat-grid" style={{ marginTop: 16 }}>
          <Card size="small"><Statistic title={`${latest.report_period} 营收`} value={money(latest.revenue)} /></Card>
          <Card size="small"><Statistic title="净利润" value={money(latest.net_profit)} /></Card>
          <Card size="small"><Statistic title="ROE" value={percent(latest.roe, true)} /></Card>
          <Card size="small"><Statistic title="利润同比" value={percent(latest.yoy_profit, true)} /></Card>
        </div>
      ) : null}
      {reports.length ? (
        <>
          <EChart option={option} height={330} />
          <Table
            size="small"
            rowKey="report_period"
            columns={columns}
            dataSource={[...reports].reverse()}
            pagination={false}
            scroll={{ x: 900 }}
          />
        </>
      ) : <Empty description="暂无财报数据" />}
    </>
  );
}

export default function StockDetailPage() {
  const { symbol } = useParams();
  const navigate = useNavigate();
  const [groups, setGroups] = useState([]);
  const [overview, setOverview] = useState(null);
  const [intraday, setIntraday] = useState(null);
  const [intradayError, setIntradayError] = useState(null);
  const [chips, setChips] = useState(null);
  const [chipLoading, setChipLoading] = useState(true);
  const chipCacheRef = useRef(new Map());
  const chipRequestRef = useRef(0);
  const chipTimerRef = useRef(null);
  const chipDateRef = useRef(null);
  const [fundFlow, setFundFlow] = useState(null);
  const [f10, setF10] = useState(null);
  const [loading, setLoading] = useState(true);
  const [period, setPeriod] = useState("day");
  const [adjust, setAdjust] = useState("qfq");
  const [dateRange, setDateRange] = useState([null, null]);
  const [indicators, setIndicators] = useState({
    ma: true, boll: false, volume: true, macd: true, kdj: true, rsi: false,
  });
  const [socialPosts, setSocialPosts] = useState([]);

  useEffect(() => {
    let cancelled = false;
    socialStockPosts(symbol, { limit: 10 })
      .then((payload) => {
        if (!cancelled) setSocialPosts(payload.items || []);
      })
      .catch(() => {
        if (!cancelled) setSocialPosts([]);
      });
    return () => {
      cancelled = true;
    };
  }, [symbol]);

  const loadMembership = useCallback(async () => {
    try {
      setGroups(await api.get(`/api/watchlist/membership/${encodeURIComponent(symbol)}`));
    } catch (error) {
      message.error(`加载自选分组失败：${errorText(error)}`);
    }
  }, [symbol]);

  useEffect(() => {
    loadMembership();
  }, [loadMembership]);

  useEffect(() => {
    let cancelled = false;
    const initialChipRequest = ++chipRequestRef.current;
    window.clearTimeout(chipTimerRef.current);
    chipCacheRef.current.clear();
    chipDateRef.current = null;
    const encoded = encodeURIComponent(symbol);
    setLoading(true);
    setChipLoading(true);
    setOverview(null);
    setIntraday(null);
    setIntradayError(null);
    setChips(null);
    setFundFlow(null);
    setF10(null);
    const requests = [
      ["个股资料", api.get(`/api/stocks/${encoded}/overview`), setOverview],
      ["分时", api.get(`/api/stocks/${encoded}/intraday`), setIntraday],
      ["筹码", api.get(`/api/stocks/${encoded}/chip-distribution`), setChips],
      ["资金流", api.get(`/api/stocks/${encoded}/fund-flow`), setFundFlow],
      ["F10", api.get(`/api/stocks/${encoded}/f10`), setF10],
    ];
    Promise.allSettled(requests.map(([, request]) => request)).then((results) => {
      if (cancelled) return;
      const errors = [];
      results.forEach((result, index) => {
        const [label, , setter] = requests[index];
        if (result.status === "fulfilled") {
          if (label === "筹码") {
            const value = result.value;
            if (value.as_of) chipCacheRef.current.set(value.as_of, value);
            if (initialChipRequest === chipRequestRef.current) {
              chipDateRef.current = value.as_of;
              setter(value);
            }
          } else setter(result.value);
        } else {
          const reason = errorText(result.reason);
          if (label === "分时") setIntradayError(reason);
          errors.push(`${label}: ${reason}`);
        }
      });
      if (errors.length) message.error(`部分行情加载失败：${errors.join("；")}`);
      if (initialChipRequest === chipRequestRef.current) setChipLoading(false);
      setLoading(false);
    });
    return () => {
      cancelled = true;
      chipRequestRef.current += 1;
      window.clearTimeout(chipTimerRef.current);
    };
  }, [symbol]);

  const handleChipCrosshair = useCallback((crosshair) => {
    const end = crosshairTradeDate(crosshair);
    if (!end || end === chipDateRef.current) return;
    chipDateRef.current = end;
    window.clearTimeout(chipTimerRef.current);
    const requestId = ++chipRequestRef.current;
    const cached = chipCacheRef.current.get(end);
    if (cached) {
      setChips(cached);
      setChipLoading(false);
      return;
    }

    setChipLoading(true);
    // 快速划过 K 线时只请求最后停留的交易日；已计算日期直接命中缓存。
    chipTimerRef.current = window.setTimeout(() => {
      api.get(`/api/stocks/${encodeURIComponent(symbol)}/chip-distribution`, { end })
        .then((value) => {
          if (requestId !== chipRequestRef.current) return;
          chipCacheRef.current.set(end, value);
          if (value.as_of) chipCacheRef.current.set(value.as_of, value);
          chipDateRef.current = value.as_of || end;
          setChips(value);
        })
        .catch((error) => {
          if (requestId === chipRequestRef.current) {
            message.error(`加载 ${end} 筹码失败：${errorText(error)}`);
          }
        })
        .finally(() => {
          if (requestId === chipRequestRef.current) setChipLoading(false);
        });
    }, 120);
  }, [symbol]);

  const toggle = async (group, checked) => {
    try {
      if (checked) {
        await api.post("/api/watchlist", { symbol, group_id: group.group_id });
      } else {
        await api.del(`/api/watchlist/${encodeURIComponent(symbol)}?group_id=${group.group_id}`);
      }
      message.success(checked ? `已加入 ${group.name}` : `已移出 ${group.name}`);
      await loadMembership();
    } catch (error) {
      message.error(`更新自选失败：${errorText(error)}`);
    }
  };

  const profile = overview?.profile || {};
  const quote = overview?.quote;
  const minute = isMinutePeriod(period);
  const rawPriceOnly = period === "intraday" || minute;

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Card loading={loading && !overview}>
        <Space wrap align="center" size={16} style={{ marginBottom: 16 }}>
          <StockSearch onSelect={(hit) => navigate(`/stocks/${encodeURIComponent(hit.symbol)}`)} />
          <Typography.Title level={3} style={{ margin: 0 }}>
            {profile.name || symbol} <Typography.Text type="secondary">{profile.symbol || symbol}</Typography.Text>
          </Typography.Title>
          {profile.board ? <Tag color="blue">{profile.board}</Tag> : null}
          <Tag>历史研究数据</Tag>
        </Space>
        {quote ? (
          <div className="stat-grid">
            <Statistic title={`最新收盘（${quote.trade_date}）`} value={num(quote.close)} valueStyle={{ color: color(quote.change) }} />
            <Statistic title="涨跌额" value={signed(quote.change)} valueStyle={{ color: color(quote.change) }} />
            <Statistic title="涨跌幅" value={`${signed(quote.pct_change)}%`} valueStyle={{ color: color(quote.pct_change) }} />
            <Statistic title="今开 / 最高" value={`${num(quote.open)} / ${num(quote.high)}`} />
            <Statistic title="最低 / 昨收" value={`${num(quote.low)} / ${num(quote.previous_close)}`} />
            <Statistic title="成交额" value={money(quote.amount)} />
            <Statistic title="换手率" value={percent(quote.turnover_rate, true)} />
          </div>
        ) : <Empty description="暂无日线行情" />}
      </Card>

      <Card title="加入自选" size="small">
        <Space wrap>
          {groups.map((group) => (
            <Checkbox key={group.group_id} checked={group.added} onChange={(event) => toggle(group, event.target.checked)}>
              {group.name}
            </Checkbox>
          ))}
        </Space>
      </Card>

      <Card title="行情图表">
        <Space wrap style={{ marginBottom: 12 }}>
          <Segmented
            value={minute ? "" : period}
            onChange={setPeriod}
            options={[
              { value: "intraday", label: "分时" },
              { value: "day", label: "日 K" },
              { value: "week", label: "周 K" },
              { value: "month", label: "月 K" },
            ]}
          />
          <Dropdown
            trigger={["hover"]}
            menu={{
              items: MINUTE_PERIODS.map((value) => ({ key: value, label: `${value} 分钟` })),
              selectedKeys: minute ? [period] : [],
              onClick: ({ key }) => setPeriod(key),
            }}
          >
            <Button type={minute ? "primary" : "default"}>{minute ? `${period} 分钟` : "分钟 K"}</Button>
          </Dropdown>
          <Tooltip title={rawPriceOnly ? "分时与分钟 K 线仅展示原始价格，不支持复权" : null}>
            <span>
              <Radio.Group
                value={adjust}
                disabled={rawPriceOnly}
                onChange={(event) => setAdjust(event.target.value)}
                options={[
                  { value: "qfq", label: "前复权" },
                  { value: "hfq", label: "后复权" },
                  { value: "raw", label: "不复权" },
                ]}
                optionType="button"
                buttonStyle="solid"
              />
            </span>
          </Tooltip>
          <DatePicker.RangePicker
            allowClear
            disabled={period === "intraday"}
            onChange={(dates) => setDateRange(dates ? dates.map((day) => day.format("YYYY-MM-DD")) : [null, null])}
          />
          {[
            ["ma", "MA"], ["boll", "BOLL"], ["volume", "VOL"],
            ["macd", "MACD"], ["kdj", "KDJ"], ["rsi", "RSI"],
          ].map(([key, label]) => (
            <Checkbox
              key={key} checked={indicators[key]} disabled={period === "intraday"}
              onChange={(event) => setIndicators((value) => ({ ...value, [key]: event.target.checked }))}
            >{label}</Checkbox>
          ))}
          <Typography.Text type="secondary">
            {rawPriceOnly ? "分时与分钟 K 线使用原始价格" : "指标均由后端统一计算"}
          </Typography.Text>
        </Space>
        {period === "intraday" ? (
          <IntradayChart payload={intraday} loading={loading} error={intradayError} />
        ) : (
          <StockKLineChart
            symbol={symbol} period={period} adjust={adjust} indicators={indicators}
            start={dateRange[0]} end={dateRange[1]} realtime
            onCrosshairChange={handleChipCrosshair}
            chipDistribution={chips}
            chipLoading={chipLoading}
          />
        )}
      </Card>
      <Card title="主力资金流" loading={loading && !fundFlow}><FundFlowChart payload={fundFlow} /></Card>
      <Card title="公司资料、板块归属与财报" loading={loading && !f10}><FinancialPanel payload={f10} /></Card>
      <Card title="社区讨论" size="small">
        {socialPosts.length === 0 ? (
          <Empty description="暂无社区讨论（或社区采集未启用）" />
        ) : (
          <Table
            rowKey="post_id"
            size="small"
            pagination={false}
            dataSource={socialPosts}
            columns={[
              { title: "时间", dataIndex: "published_at", width: 160, render: (v) => (v ? String(v).slice(0, 16).replace("T", " ") : "-") },
              { title: "标题", dataIndex: "title", render: (v, row) => <a href={row.url} target="_blank" rel="noreferrer">{v || "(无标题)"}</a> },
              { title: "来源", dataIndex: "platform", width: 100, render: (v) => <Tag>{v === "taoguba" ? "淘股吧" : "同花顺"}</Tag> },
              { title: "阅读", dataIndex: "view_count", width: 90, render: (v) => v ?? "-" },
            ]}
          />
        )}
      </Card>
    </Space>
  );
}
