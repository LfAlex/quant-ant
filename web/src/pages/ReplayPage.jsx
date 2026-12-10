import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Drawer,
  Empty,
  Input,
  Row,
  Select,
  Space,
  Statistic,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { QuestionCircleOutlined, ReloadOutlined } from "@ant-design/icons";
import EChart from "../components/EChart.jsx";
import StockLink from "../components/StockLink.jsx";
import StockKLineChart from "../components/StockKLineChart.jsx";
import { buildIntradayOption } from "../components/intraday.js";
import { api, errorText } from "../api.js";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";
import {
  money, signColor, SEAT_COLORS, SEAT_TAG_COLUMN, REASON_SCOPE_COLUMN,
  amountText, BUY_AMOUNT_COLOR, SELL_AMOUNT_COLOR,
} from "../components/lhbShared.jsx";
import { useStockDrawer } from "../components/stockDrawerContext.js";
import {
  cachedReplay, rememberReplay, replayInFlight, rememberInFlight, clearReplayCache,
} from "../replayCache.js";

// 龙虎榜展示口径统一由共享模块提供，历史用例仍从本页导入这些符号。
export * from "../components/lhbShared.jsx";

function num(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return Number(value).toFixed(digits);
}

function pct(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(2)}%`;
}

// 爆量榜 / 换手异常榜：后端已按入榜规则优先级排好序并给出 rank/priority，
// 前端默认按名次升序展示，同时提供表头排序供临时切换。列定义放模块级保持引用稳定。
export const numSorter = (field) => (a, b) => (Number(a[field]) || 0) - (Number(b[field]) || 0);
export const PRIORITY_COLORS = ["red", "orange", "blue", "default"];
export const volumeRankColumn = {
  title: "名次",
  dataIndex: "rank",
  width: 64,
  sorter: (a, b) => (a.rank ?? 0) - (b.rank ?? 0),
  defaultSortOrder: "ascend",
  render: (value) => value ?? "-",
};
export const volumePriorityColumn = {
  title: "入榜优先级",
  dataIndex: "priority_label",
  width: 130,
  sorter: (a, b) => (a.priority ?? 9) - (b.priority ?? 9),
  render: (value, record) => (
    <Tag color={PRIORITY_COLORS[record.priority] || "default"}>{value || "-"}</Tag>
  ),
};
export const VOLUME_BURST_COLUMNS = [
  volumeRankColumn,
  { title: "股票", dataIndex: "symbol", width: 180, render: (value) => <StockLink symbol={value} /> },
  volumePriorityColumn,
  { title: "涨幅", dataIndex: "pct_change", width: 90, render: (value) => pct(value), sorter: numSorter("pct_change") },
  { title: "量比(5日)", dataIndex: "vol_ratio_5", width: 100, render: (value) => num(value, 2), sorter: numSorter("vol_ratio_5") },
  { title: "额比(5日)", dataIndex: "amount_ratio_5", width: 100, render: (value) => num(value, 2), sorter: numSorter("amount_ratio_5") },
  { title: "换手比", dataIndex: "turnover_ratio_5", width: 100, render: (value) => num(value, 2), sorter: numSorter("turnover_ratio_5") },
  {
    title: "换手率", dataIndex: "turnover_rate", width: 90,
    render: (value) => (value === null || value === undefined ? "-" : `${num(Number(value) * 100)}%`),
    sorter: numSorter("turnover_rate"),
  },
  { title: "成交额", dataIndex: "amount", width: 110, render: (value) => money(value), sorter: numSorter("amount") },
  { title: "爆量分", dataIndex: "score", width: 90, sorter: numSorter("score") },
];
export const VOLUME_TURNOVER_COLUMNS = [
  volumeRankColumn,
  { title: "股票", dataIndex: "symbol", width: 180, render: (value) => <StockLink symbol={value} /> },
  volumePriorityColumn,
  {
    title: "换手率", dataIndex: "turnover_rate", width: 90,
    render: (value) => (value === null || value === undefined ? "-" : `${num(Number(value) * 100)}%`),
    sorter: numSorter("turnover_rate"),
  },
  { title: "换手比(5日)", dataIndex: "turnover_ratio_5", width: 110, render: (value) => num(value, 2), sorter: numSorter("turnover_ratio_5") },
  { title: "涨幅", dataIndex: "pct_change", width: 90, render: (value) => pct(value), sorter: numSorter("pct_change") },
  { title: "成交额", dataIndex: "amount", width: 110, render: (value) => money(value), sorter: numSorter("amount") },
];

const STAGE_COLORS = { 冰点: "blue", 修复: "cyan", 发酵: "orange", 高潮: "red", 退潮: "purple" };
// 全站分页约定：Table 的 pagination 用 defaultPageSize（非受控），不要写 pageSize。
// antd usePagination 的 mergedPagination = extendsObject(innerPagination, paginationObj)，
// 外部传入的受控 pageSize 会在每次渲染覆盖内部 refreshPagination 的切换结果，
// 表现为「每页条数」点击后立刻回弹；翻页正常（current 来自内部状态）。
// 守卫用例见 src/tablePagination.test.js。

// 席位净买榜：后端已按净买额降序返回，四列数值指标支持页面内点击排序。
// 金额与涉及个股数默认首次点击为降序（大额 / 多股在前），与榜单直觉一致；
// 列定义放模块级保持引用稳定，也便于单测覆盖。
const SEAT_NUMERIC_SORT_DIRECTIONS = ["descend", "ascend"];
export const TRADER_SEAT_COLUMNS = [
  {
    title: "席位",
    dataIndex: "seat_name",
    width: 260,
    ellipsis: true,
    // 名称过长时按列宽截断，悬停显示全称
    render: (value) => (value ? <Tooltip title={value}><span>{value}</span></Tooltip> : "-"),
  },
  {
    title: "类型",
    dataIndex: "category",
    width: 80,
    render: (value) => <Tag color={SEAT_COLORS[value] || "default"}>{value}</Tag>,
  },
  SEAT_TAG_COLUMN,
  REASON_SCOPE_COLUMN,
  {
    title: "买入",
    dataIndex: "buy_amount",
    width: 110,
    render: (value) => amountText(value, BUY_AMOUNT_COLOR),
    sorter: numSorter("buy_amount"),
    sortDirections: SEAT_NUMERIC_SORT_DIRECTIONS,
  },
  {
    title: "卖出",
    dataIndex: "sell_amount",
    width: 110,
    render: (value) => amountText(value, SELL_AMOUNT_COLOR),
    sorter: numSorter("sell_amount"),
    sortDirections: SEAT_NUMERIC_SORT_DIRECTIONS,
  },
  {
    title: "净买额",
    dataIndex: "net_amount",
    width: 120,
    render: (value) => (
      <Typography.Text type={signColor(value)}>{money(value)}</Typography.Text>
    ),
    sorter: numSorter("net_amount"),
    defaultSortOrder: "descend",
    sortDirections: SEAT_NUMERIC_SORT_DIRECTIONS,
  },
  {
    title: "涉及个股",
    dataIndex: "symbols",
    width: 90,
    sorter: numSorter("symbols"),
    sortDirections: SEAT_NUMERIC_SORT_DIRECTIONS,
  },
];

export const MAX_LADDER_TAGS = 3;

export function splitLadderTags(tags = [], limit = MAX_LADDER_TAGS) {
  const list = Array.isArray(tags) ? tags.filter(Boolean) : [];
  return { visible: list.slice(0, limit), hidden: list.slice(limit) };
}

// 连板梯队：同一只股票只保留一次，合并其所在题材的全部标签（按题材顺序取前若干为重要标签）
export function buildMergedLadder(ladder = []) {
  const seen = new Set();
  return (ladder || []).map((level) => {
    const themes = level?.themes?.length
      ? level.themes
      : [{ name: "全部", symbols: level?.symbols || [] }];
    const merged = new Map();
    for (const theme of themes) {
      for (const item of theme?.symbols || []) {
        if (!item?.symbol) continue;
        let entry = merged.get(item.symbol);
        if (!entry) {
          if (seen.has(item.symbol)) continue;
          entry = { ...item, tags: [] };
          merged.set(item.symbol, entry);
          seen.add(item.symbol);
        }
        const tag = theme.name || "未分类";
        if (!entry.tags.includes(tag)) entry.tags.push(tag);
      }
    }
    return { ...level, symbols: Array.from(merged.values()) };
  });
}

// 龙虎榜复盘查询条件：个股按代码/名称模糊搜索，席位按标签（如「章盟主」）精确筛选。
export function filterTraderSymbols(rows = [], keyword = "") {
  const list = Array.isArray(rows) ? rows : [];
  const needle = String(keyword || "").trim().toLowerCase();
  if (!needle) return list;
  return list.filter((row) => (
    String(row?.symbol || "").toLowerCase().includes(needle)
    || String(row?.name || "").toLowerCase().includes(needle)
  ));
}

export function filterSeatsByTag(rows = [], tag = null) {
  const list = Array.isArray(rows) ? rows : [];
  if (!tag) return list;
  return list.filter((row) => String(row?.seat_tag || "") === tag);
}

// 标签下拉选项来自当日席位：按出现次数降序，次数相同按中文名排序。
export function buildSeatTagOptions(rows = []) {
  const counts = new Map();
  for (const row of Array.isArray(rows) ? rows : []) {
    const tag = String(row?.seat_tag || "").trim();
    if (tag) counts.set(tag, (counts.get(tag) || 0) + 1);
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh-CN"))
    .map(([tag]) => ({ value: tag, label: tag }));
}

function LadderTags({ tags }) {
  const { visible, hidden } = splitLadderTags(tags);
  if (!visible.length) return null;
  return (
    <Space size={4} wrap>
      {visible.map((tag) => <Tag key={tag} color="blue">{tag}</Tag>)}
      {hidden.length ? (
        <Tooltip
          title={
            <div>
              <div>全部标签（{tags.length}）</div>
              {tags.map((tag) => <div key={tag}>{tag}</div>)}
            </div>
          }
        >
          <Tag color="default" style={{ cursor: "help", marginInlineEnd: 0 }}>
            +{hidden.length}
          </Tag>
        </Tooltip>
      ) : null}
    </Space>
  );
}

const TEMPLATES = [
  { key: "limit-up", label: "涨停复盘" },
  { key: "top-traders", label: "龙虎榜复盘" },
  { key: "volume", label: "爆量复盘" },
  { key: "sentiment", label: "情绪复盘" },
];

const emptyPayload = () => Object.fromEntries(TEMPLATES.map((item) => [item.key, null]));

// 复盘四个模板按交易日是静态数据：模块级缓存让「切页面回来 / 反复切日期」
// 不再重复发 4 个请求；in-flight 去重避免快速切日期时多轮并发在途。
// 实现见 src/replayCache.js，后端另有按 (模板, 交易日, 数据版本) 的结果缓存。

function pctChange(value) {
  if (value === null || value === undefined) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(1)}%`;
}

function CurveChart({ curve, loading }) {
  const missingDays = curve.filter((item) => item.missing);
  const option = useMemo(
    () => ({
      tooltip: { trigger: "axis" },
      legend: { bottom: 0 },
      grid: { left: 46, right: 16, top: 24, bottom: 46 },
      xAxis: { type: "category", data: curve.map((item) => item.trade_date.slice(5)) },
      yAxis: { type: "value" },
      series: [
        {
          name: "涨停",
          type: "bar",
          data: curve.map((item) => (item.missing ? null : item.limit_up ?? null)),
          itemStyle: { color: "#d9363e" },
        },
        {
          name: "炸板",
          type: "bar",
          data: curve.map((item) => (item.missing ? null : item.limit_break ?? null)),
          itemStyle: { color: "#fa8c16" },
        },
        {
          name: "最高板",
          type: "line",
          smooth: true,
          connectNulls: false,
          yAxisIndex: 0,
          data: curve.map((item) => (item.missing ? null : item.max_boards ?? null)),
          lineStyle: { color: "#2f6fed" },
        },
      ],
    }),
    [curve]
  );
  return curve.length ? (
    <div>
      <Typography.Paragraph type="secondary" className="curve-chart-note">
        空白为未采集，0 为数据源成功返回空池；缺失 {missingDays.length} 天
        {missingDays.length ? `：${missingDays.map((item) => item.trade_date).join("、")}` : ""}
      </Typography.Paragraph>
      <EChart option={option} height={300} />
    </div>
  ) : <Empty description={loading ? "加载中" : "窗口内无涨停数据"} />;
}

function SeatStockDetails({ seat, onSelect }) {
  const stockList = (items, field) => items.length ? (
    <Space direction="vertical" size={4}>
      {items.map((item) => (
        <Button key={item.symbol} type="link" size="small" onClick={() => onSelect(item.symbol)}>
          {item.name || item.symbol} · {field === "buy_amount" ? "买入" : "卖出"} {money(item[field])}
        </Button>
      ))}
    </Space>
  ) : <Typography.Text type="secondary">无</Typography.Text>;
  return (
    <Row gutter={24}>
      <Col span={12}>
        <Typography.Text strong>买入个股</Typography.Text>
        {stockList(seat.bought_stocks || [], "buy_amount")}
      </Col>
      <Col span={12}>
        <Typography.Text strong>卖出个股</Typography.Text>
        {stockList(seat.sold_stocks || [], "sell_amount")}
      </Col>
    </Row>
  );
}

function Thermometer({ sentiment }) {
  const value = sentiment?.thermometer?.value ?? sentiment?.summary?.thermometer ?? 0;
  const option = useMemo(
    () => ({
      series: [
        {
          type: "gauge",
          min: 0,
          max: 100,
          startAngle: 210,
          endAngle: -30,
          axisLine: {
            lineStyle: {
              width: 18,
              color: [
                [0.2, "#1677ff"],
                [0.45, "#13c2c2"],
                [0.7, "#fa8c16"],
                [0.85, "#f5222d"],
                [1, "#722ed1"],
              ],
            },
          },
          pointer: { width: 4 },
          axisTick: { show: false },
          splitLine: { length: 10 },
          axisLabel: { distance: 22, fontSize: 11 },
          detail: {
            valueAnimation: true,
            formatter: (value) => num(value, 1),
            fontSize: 26,
            offsetCenter: [0, "55%"],
          },
          data: [{ value }],
        },
      ],
    }),
    [value]
  );
  return <EChart option={option} height={260} />;
}

export default function ReplayPage() {
  const { tradeDate, setTradeDate, error: calendarError } = useLatestTradeDate(undefined, { dataOnly: true });
  const [payloads, setPayloads] = useState(emptyPayload);
  const [loading, setLoading] = useState(false);
  const [stockKeyword, setStockKeyword] = useState("");
  const [seatTag, setSeatTag] = useState(null);
  const drawer = useStockDrawer();

  const load = useCallback((date, force = false) => {
    if (!date) {
      return undefined;
    }
    const day = date.format("YYYY-MM-DD");
    const cached = cachedReplay(day);
    if (!force && cached) {
      setPayloads(cached);
      setLoading(false);
      return undefined;
    }
    if (force) clearReplayCache(day);
    let cancelled = false;
    setLoading(true);
    let pending = replayInFlight(day);
    if (!pending) {
      pending = rememberInFlight(
        day,
        Promise.all(
          TEMPLATES.map((item) =>
            api
              .get(`/api/replay/${day}/${item.key}`)
              .then((data) => [item.key, data])
              .catch((error) => [item.key, { error: errorText(error) }])
          )
        ),
      );
    }
    pending.then((results) => {
      if (cancelled) {
        return;
      }
      const next = emptyPayload();
      const errors = [];
      for (const [key, data] of results) {
        if (data && data.error) {
          errors.push(`${key}: ${data.error}`);
          continue;
        }
        next[key] = data;
      }
      if (!errors.length) rememberReplay(day, next);
      setPayloads(next);
      if (errors.length) {
        message.error(`部分模板加载失败：${errors.join("；")}`);
      }
      setLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => load(tradeDate), [load, tradeDate]);

  // 换交易日后当日席位标签集合可能变化，清空上一日遗留的筛选条件。
  useEffect(() => {
    setStockKeyword("");
    setSeatTag(null);
  }, [tradeDate]);

  const limitUp = payloads["limit-up"];
  const traders = payloads["top-traders"];
  const volume = payloads.volume;
  const sentiment = payloads.sentiment;

  const seatTagOptions = useMemo(() => buildSeatTagOptions(traders?.seats), [traders]);
  const filteredSeats = useMemo(
    () => filterSeatsByTag(traders?.seats, seatTag),
    [traders, seatTag],
  );
  const filteredSymbols = useMemo(
    () => filterTraderSymbols(traders?.symbols, stockKeyword),
    [traders, stockKeyword],
  );

  const limitUpOption = {
    summary: limitUp?.summary || {},
    curve: limitUp?.curve || [],
  };

  const poolColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value, record) => <StockLink symbol={value} name={record.name} />,
    },
    {
      title: "题材概念",
      dataIndex: "concepts",
      width: 200,
      render: (values) => (values || []).slice(0, 3).map((value) => <Tag key={value}>{value}</Tag>),
    },
    {
      title: "主力净流入",
      dataIndex: "main_net_amount",
      width: 120,
      render: (value) => money(value),
    },
    {
      title: "连板",
      dataIndex: "consec_boards",
      width: 70,
      render: (value) => (value === null || value === undefined ? "-" : `${value} 板`),
    },
    { title: "首封", dataIndex: "first_time", width: 100 },
    { title: "末封", dataIndex: "last_time", width: 100 },
    { title: "开板", dataIndex: "open_count", width: 70 },
    { title: "封单额", dataIndex: "seal_amount", width: 110, render: (value) => money(value) },
    { title: "封成比", dataIndex: "seal_rate", width: 90, render: (value) => pctChange(value) },
    {
      title: "换手率",
      dataIndex: "turnover_rate",
      width: 90,
      render: (value) => (value === null || value === undefined ? "-" : `${num(Number(value) * 100)}%`),
    },
    { title: "成交额", dataIndex: "amount", width: 110, render: (value) => money(value) },
  ];

  const symbolColumns = [
    {
      title: "股票",
      dataIndex: "symbol",
      width: 180,
      render: (value, record) => (
        <Button
          type="link"
          onClick={(event) => {
            event.stopPropagation();
            drawer?.openStockDrawer?.({
              symbol: value,
              name: record.name || "",
              initialTab: "lhb",
              lhbDate: tradeDate?.format("YYYY-MM-DD") || null,
            });
          }}
        >
          {record.name ? `${record.name} ${value}` : value}
        </Button>
      ),
    },
    {
      title: "上榜原因",
      dataIndex: "reasons",
      width: 240,
      ellipsis: true,
      // 多张榜时金额取代表榜（优先单日），这里标出当日总榜数
      render: (value, record) => {
        const text = Array.isArray(value) ? value.join(" / ") : "-";
        const extra = Number(record?.board_count) > 1 ? ` ·共 ${record.board_count} 张榜` : "";
        return `${text}${extra}`;
      },
    },
    REASON_SCOPE_COLUMN,
    { title: "买入", dataIndex: "buy_amount", width: 110, render: (value) => money(value) },
    { title: "卖出", dataIndex: "sell_amount", width: 110, render: (value) => money(value) },
    {
      title: "净买额",
      dataIndex: "net_amount",
      width: 120,
      render: (value) => (
        <Typography.Text type={signColor(value)}>{money(value)}</Typography.Text>
      ),
    },
  ];

  const componentRows = Object.entries(sentiment?.five_stage?.components || {}).map(([key, item]) => ({
    key,
    name: {
      limit_up: "涨停家数",
      height: "连板高度",
      seal: "封板率",
      breadth: "涨跌家数",
      margin: "两融变化",
    }[key] || key,
    ...item,
  }));

  const ladder = useMemo(() => buildMergedLadder(limitUp?.ladder), [limitUp?.ladder]);
  const seal = limitUp?.seal_quality || {};
  const limitUpTab = (
    <div className="page-stack">
      {limitUp?.empty ? (
        <Alert type="info" showIcon message="当日无涨停池数据" description="请确认已运行 ingest_limit_pool 或完整日终链路。" />
      ) : null}
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="涨停" value={limitUpOption.summary.limit_up ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="炸板" value={limitUpOption.summary.limit_break ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="炸板率" value={num((limitUpOption.summary.break_rate ?? 0) * 100, 1)} suffix="%" />
        </Card>
        <Card loading={loading}>
          <Statistic title="最高连板" value={limitUpOption.summary.max_boards ?? 0} suffix="板" />
        </Card>
        <Card loading={loading}>
          <Statistic title="一字板" value={seal.one_word_count ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="平均封成比" value={pctChange(seal.avg_seal_rate)} />
        </Card>
      </div>
      <Card title={`近 ${limitUpOption.summary.window_days ?? 20} 日涨停/炸板曲线`} loading={loading}>
        <CurveChart curve={limitUpOption.curve} loading={loading} />
      </Card>
      <Card title="连板梯队" loading={loading}>
        {ladder.length ? (
          <div className="page-stack">
            {ladder.map((level) => (
              <div key={level.boards}>
                <Space size={8} wrap>
                  <Tag color="red">{level.boards} 板</Tag>
                  <Typography.Text strong>{level.count} 家</Typography.Text>
                  <Typography.Text type="secondary">按首封时间、主力净流入排序</Typography.Text>
                </Space>
                <div className="tag-list" style={{ marginTop: 12 }}>
                  {level.symbols.map((item) => (
                    <div
                      key={item.symbol}
                      style={{
                        display: "flex",
                        alignItems: "center",
                        flexWrap: "wrap",
                        gap: "4px 8px",
                        padding: "4px 0",
                      }}
                    >
                      <StockLink symbol={item.symbol} name={item.name} />
                      <Typography.Text type="secondary">
                        {String(item.first_time || "-").includes(":")
                          ? String(item.first_time).slice(11, 19)
                          : item.first_time}
                        {item.main_net_amount !== null && item.main_net_amount !== undefined
                          ? ` · 主力 ${money(item.main_net_amount)}`
                          : ""}
                      </Typography.Text>
                      <LadderTags tags={item.tags} />
                    </div>
                  ))}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <Empty description="暂无连板梯队" />
        )}
      </Card>
      <Row gutter={16}>
        <Col xs={24} xl={12}>
          <Card title="涨停龙头" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={limitUp?.leaders || []}
              columns={poolColumns}
              pagination={{ defaultPageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 只` }}
              scroll={{ x: 900 }}
              locale={{ emptyText: <Empty description="暂无涨停个股" /> }}
            />
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card title="炸板榜" loading={loading}>
            <Table
              size="small"
              rowKey="symbol"
              dataSource={limitUp?.break_list || []}
              columns={poolColumns}
              pagination={{ defaultPageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 只` }}
              scroll={{ x: 900 }}
              locale={{ emptyText: <Empty description="暂无炸板个股" /> }}
            />
          </Card>
        </Col>
      </Row>
    </div>
  );

  const traderTab = (
    <div className="page-stack">
      {traders?.empty ? (
        <Alert type="info" showIcon message="当日无龙虎榜数据" description="请确认已运行 ingest_top_traders 或完整日终链路。" />
      ) : null}
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="席位记录" value={traders?.summary?.rows ?? 0} suffix="条" />
        </Card>
        <Card loading={loading}>
          <Statistic title="独立席位" value={traders?.summary?.seats ?? 0} suffix="个" />
        </Card>
        <Card loading={loading}>
          <Statistic title="涉及个股" value={traders?.summary?.symbols ?? 0} suffix="只" />
        </Card>
        {(traders?.categories || []).map((item) => (
          <Card key={item.label} loading={loading}>
            <Statistic
              title={`${item.label}净买`}
              value={money(item.net)}
              valueStyle={{ color: Number(item.net) >= 0 ? "#d9363e" : "#2f9e44" }}
            />
            <Typography.Text type="secondary">{item.rows} 条</Typography.Text>
          </Card>
        ))}
      </div>
      <Row gutter={16}>
        <Col xs={24} xl={12}>
          <Card
            title={(
              <Space size={6}>
                席位净买榜
                <Tooltip title={(
                  <div style={{ maxWidth: 320 }}>
                    <div>席位标签依据公开资料的市场共识整理（淘股吧 / 东方财富 / 新浪等），非交易所官方认定；游资会更换营业部，仅供参考。</div>
                    <div style={{ marginTop: 6 }}>
                      「口径」：单日榜金额为当日；多日累计榜（连续三个交易日 / 严重异常期间等）为区间合计，
                      不等于当日成交额，也无法对应单日分时。
                    </div>
                  </div>
                )}>
                  <QuestionCircleOutlined style={{ color: "#999" }} />
                </Tooltip>
              </Space>
            )}
            loading={loading}
            extra={(
              <Select
                allowClear
                showSearch
                size="small"
                optionFilterProp="label"
                style={{ width: 180 }}
                placeholder="按标签筛选"
                aria-label="按席位标签筛选"
                value={seatTag}
                onChange={setSeatTag}
                options={seatTagOptions}
              />
            )}
          >
            <Table
              size="small"
              rowKey="seat_name"
              dataSource={filteredSeats}
              columns={TRADER_SEAT_COLUMNS}
              pagination={{ defaultPageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 个席位` }}
              expandable={{
                expandedRowRender: (record) => (
                  <SeatStockDetails
                    seat={record}
                    onSelect={(sym) => drawer?.openStockDrawer?.({ symbol: sym, initialTab: "lhb" })}
                  />
                ),
              }}
              scroll={{ x: 975 }}
              locale={{ emptyText: <Empty description={seatTag ? `暂无「${seatTag}」席位` : "暂无席位数据"} /> }}
            />
          </Card>
        </Col>
        <Col xs={24} xl={12}>
          <Card
            title="上榜个股（点击下钻）"
            loading={loading}
            extra={(
              <Input
                allowClear
                size="small"
                style={{ width: 200 }}
                placeholder="搜股票代码 / 名称"
                aria-label="搜索上榜个股"
                value={stockKeyword}
                onChange={(event) => setStockKeyword(event.target.value)}
              />
            )}
          >
            <Table
              size="small"
              rowKey="symbol"
              dataSource={filteredSymbols}
              columns={symbolColumns}
              pagination={{ defaultPageSize: 10, showSizeChanger: true, pageSizeOptions: [10, 20, 50, 100], showTotal: (total) => `共 ${total} 只` }}
              onRow={(record) => ({
                onClick: () => drawer?.openStockDrawer?.({
                  symbol: record.symbol,
                  name: record.name || "",
                  initialTab: "lhb",
                  lhbDate: tradeDate?.format("YYYY-MM-DD") || null,
                }),
                style: { cursor: "pointer" },
              })}
              scroll={{ x: 875 }}
              locale={{ emptyText: <Empty description={stockKeyword ? `未找到「${stockKeyword}」` : "暂无个股数据"} /> }}
            />
          </Card>
        </Col>
      </Row>
    </div>
  );

  const volumeTab = (
    <div className="page-stack">
      {volume?.empty ? (
        <Alert type="info" showIcon message="当日无爆量数据" description="需要在 data/daily 中存在当月日线分区。" />
      ) : null}
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="样本个股" value={volume?.summary?.symbols ?? 0} suffix="只" />
        </Card>
        <Card loading={loading}>
          <Statistic
            title={`量比≥${num(volume?.summary?.ratio_threshold, 1)}`}
            value={volume?.summary?.above_threshold ?? 0}
            suffix="只"
          />
        </Card>
        <Card loading={loading}>
          <Statistic title="平均量比" value={num(volume?.stats?.avg_vol_ratio, 2)} />
        </Card>
        <Card loading={loading}>
          <Statistic title="最大量比" value={num(volume?.stats?.max_vol_ratio, 2)} />
        </Card>
        <Card loading={loading}>
          <Statistic title="上涨 / 下跌" value={`${volume?.stats?.up_count ?? 0} / ${volume?.stats?.down_count ?? 0}`} />
        </Card>
      </div>
      <Row gutter={16}>
        <Col xs={24} xl={14}>
          <Card
            loading={loading}
            title={
              <Space size={6}>
                爆量榜（量比 × 涨幅）
                <Tooltip title="入榜规则：近 5 日有有效成交量、涨跌幅有效；爆量分 = 量比 × 涨跌幅(%)，按分数降序取前 30。量比 = 当日成交量 ÷ 近 5 日平均成交量。排序优先级：① 量比达标(≥2)且放量上涨 → ② 量比达标 → ③ 放量上涨(量比未达标) → ④ 其他；同一优先级内按爆量分降序。可点击表头切换排序。">
                  <QuestionCircleOutlined style={{ color: "#999" }} />
                </Tooltip>
              </Space>
            }
          >
            <Table
              size="small"
              rowKey="symbol"
              dataSource={volume?.burst || []}
              columns={VOLUME_BURST_COLUMNS}
              pagination={{ defaultPageSize: 10, showSizeChanger: false }}
              scroll={{ x: 1180 }}
              locale={{ emptyText: <Empty description="暂无爆量个股" /> }}
            />
          </Card>
        </Col>
        <Col xs={24} xl={10}>
          <Card
            loading={loading}
            title={
              <Space size={6}>
                换手异常榜
                <Tooltip
                  title={`入榜规则：换手率 ≥ ${num(Number(volume?.summary?.min_turnover_rate ?? 0.02) * 100, 0)}%，近 5 日至少 ${volume?.summary?.min_history_days ?? 3} 个有效交易日；按换手比（当日换手率 ÷ 近 5 日平均换手率）降序取前 30。换手率为小数入库，展示时换算为百分比。排序优先级：① 换手比达标(≥2)且上涨 → ② 换手比达标 → ③ 换手偏高(未达放大倍数)；同一优先级内按换手比降序。可点击表头切换排序。`}
                >
                  <QuestionCircleOutlined style={{ color: "#999" }} />
                </Tooltip>
              </Space>
            }
          >
            <Table
              size="small"
              rowKey="symbol"
              dataSource={volume?.turnover || []}
              columns={VOLUME_TURNOVER_COLUMNS}
              pagination={{ defaultPageSize: 10, showSizeChanger: false }}
              scroll={{ x: 820 }}
              locale={{ emptyText: <Empty description="暂无换手异常" /> }}
            />
          </Card>
        </Col>
      </Row>
    </div>
  );

  const breadth = sentiment?.advance_decline || {};
  const margin = sentiment?.margin || {};
  const stageInfo = sentiment?.summary || {};

  const sentimentTab = (
    <div className="page-stack">
      {sentiment?.empty ? (
        <Alert type="info" showIcon message="当日无情绪数据" description="情绪模板依赖涨停池、日线与两融明细。" />
      ) : null}
      <Row gutter={16}>
        <Col xs={24} xl={10}>
          <Card title="情绪温度计" loading={loading}>
            <Thermometer sentiment={sentiment} />
            <div className="toolbar" style={{ justifyContent: "center" }}>
              <Tag color={STAGE_COLORS[stageInfo.stage] || "default"}>{stageInfo.stage || "-"}</Tag>
              <Tag>{stageInfo.trend || "-"}</Tag>
            </div>
          </Card>
        </Col>
        <Col xs={24} xl={14}>
          <Card title="五段位置因子" loading={loading}>
            <Table
              size="small"
              rowKey="key"
              dataSource={componentRows}
              pagination={false}
              columns={[
                { title: "因子", dataIndex: "name" },
                { title: "得分", dataIndex: "score", width: 90, render: (value) => num(value, 1) },
                { title: "当前值", dataIndex: "value", width: 120, render: (value) => (value === null || value === undefined ? "-" : num(value, 2)) },
                { title: "权重", dataIndex: "weight", width: 80, render: (value) => pctChange(value) },
              ]}
              locale={{ emptyText: <Empty description="暂无情绪因子" /> }}
            />
          </Card>
        </Col>
      </Row>
      <div className="stat-grid">
        <Card loading={loading}>
          <Statistic title="涨停" value={stageInfo.limit_up ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="炸板" value={stageInfo.limit_break ?? 0} suffix="家" />
        </Card>
        <Card loading={loading}>
          <Statistic title="最高板" value={stageInfo.max_boards ?? 0} suffix="板" />
        </Card>
        <Card loading={loading}>
          <Statistic title="上涨 / 下跌" value={`${breadth.up ?? 0} / ${breadth.down ?? 0}`} />
        </Card>
        <Card loading={loading}>
          <Statistic title="两融余额" value={money(margin.balance)} />
        </Card>
        <Card loading={loading}>
          <Statistic
            title="两融 5 日变化"
            value={money(margin.delta_5d)}
            valueStyle={{ color: Number(margin.delta_5d) >= 0 ? "#d9363e" : "#2f9e44" }}
          />
        </Card>
      </div>
      <Card title="近 20 日市场情绪曲线" loading={loading}>
        <CurveChart curve={sentiment?.curve || []} loading={loading} />
      </Card>
    </div>
  );

  return (
    <div className="page-stack">
      {calendarError ? <Alert type="error" showIcon message="无法确定最近交易日" description={calendarError} /> : null}
      <Card>
        <div className="toolbar">
          <DatePicker
            value={tradeDate}
            onChange={(value) => value && setTradeDate(value)}
            allowClear={false}
            disabled={!tradeDate}
          />
          <Button
            size="small"
            icon={<ReloadOutlined />}
            disabled={!tradeDate}
            onClick={() => load(tradeDate, true)}
          >
            刷新
          </Button>
          <Typography.Text type="secondary">
            {tradeDate?.format("YYYY-MM-DD") || "正在确定最新交易日"} 复盘模板
          </Typography.Text>
          <Typography.Text type="secondary">
            收盘后由日终链路写入涨停池、龙虎榜与两融；数据全部来自本地表与 Parquet。
          </Typography.Text>
        </div>
      </Card>
      <Card>
        <Tabs
          items={TEMPLATES.map((item) => ({
            key: item.key,
            label: item.label,
            children: {
              "limit-up": limitUpTab,
              "top-traders": traderTab,
              volume: volumeTab,
              sentiment: sentimentTab,
            }[item.key],
          }))}
        />
      </Card>
    </div>
  );
}
