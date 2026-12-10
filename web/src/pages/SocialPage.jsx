import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  DatePicker,
  Empty,
  Row,
  Segmented,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import {
  errorText,
  socialAuthorStocks,
  socialAuthors,
  socialHotConcepts,
  socialHotPosts,
  socialHotStocks,
  socialRuns,
  socialPostComments,
  socialSignals,
  socialWatchAdd,
  socialWatchCheck,
  socialWatchList,
  socialWatchRemove,
} from "../api.js";
import StockLink from "../components/StockLink.jsx";
import SocialPostList from "../components/SocialPostList.jsx";
import dayjs from "dayjs";

const { Text, Title } = Typography;

const TIER_COLORS = { A: "green", B: "blue", C: "default" };
const AUTHOR_SORT_API = { latest_fans: "fans", score: "score", breadth_score: "breadth" };
const AUTHOR_SORT_DEFAULT = { field: "latest_fans", order: "descend" };
const RANK_BOARDS = {
  taoguba: [
    { label: "1小时人气", value: "popular_1h" },
    { label: "24小时人气", value: "popular_24h" },
  ],
  ths: [
    { label: "小时热榜", value: "hot_hour" },
    { label: "日热榜", value: "hot_day" },
  ],
};
export const STATUS_META = {
  ok: { type: "success", text: "采集正常" },
  empty: { type: "info", text: "当日无新讨论" },
  degraded: { type: "warning", text: "疑似风控熔断" },
  not_collected: { type: "info", text: "尚未采集" },
};

export function runStatus(runs) {
  if (!runs || runs.status === "not_collected") {
    return { ...STATUS_META.not_collected, hint: "尚未采集，不表示市场无讨论" };
  }
  const meta = STATUS_META[runs.status] || STATUS_META.not_collected;
  return { ...meta, hint: runs.hint || "" };
}

function fmt(value, digits = 2) {
  return value === null || value === undefined ? "-" : Number(value).toFixed(digits);
}

function fmtTime(value) {
  if (!value) return "-";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "-" : date.toLocaleString("zh-CN", { hour12: false });
}

const COVERAGE_SOURCES = {
  watchlist: "自选",
  limit_pool: "涨停/炸板",
  lhb: "龙虎榜",
  volume: "爆量",
  hot_rank: "热榜",
};

export function coverageSourceText(sources) {
  return (sources || []).map((item) => COVERAGE_SOURCES[item] || item).join("、");
}

export function coverageHint(committedSymbol, coverage) {
  if (!committedSymbol) {
    return "在上方搜索并选择个股，查看社区讨论、热度与热门话题";
  }
  if (!coverage) {
    return "暂无讨论";
  }
  if (coverage.post_count > 0) {
    return `该股历史累计讨论 ${coverage.post_count} 条，当前没有可展示的帖子`;
  }
  if (coverage.in_universe) {
    return `该股在社区采集范围内（${coverageSourceText(coverage.sources)}），但还没有采集到讨论`;
  }
  return "该股不在社区采集范围内（自选 + 涨停/炸板 + 龙虎榜 + 爆量 + 双平台热榜，排除首板），因此没有讨论可展示";
}

function HealthPanel({ runs }) {
  const meta = STATUS_META[runs?.status] || STATUS_META.not_collected;
  return (
    <Card title="采集健康度" size="small">
      {runs?.status === "not_collected" ? (
        <Alert type="info" showIcon message="尚未采集，不表示市场无讨论" description={runs?.hint} />
      ) : (
        <Alert type={meta.type} showIcon message={meta.text} description={runs?.hint} />
      )}
      <Row gutter={16} style={{ marginTop: 16 }}>
        <Col span={6}><Statistic title="成功" value={runs?.ok ?? 0} /></Col>
        <Col span={6}><Statistic title="无新帖" value={runs?.empty ?? 0} /></Col>
        <Col span={6}><Statistic title="失败" value={runs?.failed ?? 0} /></Col>
        <Col span={6}>
          <Statistic title="风控拦截" value={runs?.blocked ?? 0} valueStyle={{ color: runs?.blocked ? "#cf1322" : undefined }} />
        </Col>
      </Row>
    </Card>
  );
}

export default function SocialPage() {
  const [platform, setPlatform] = useState("taoguba");
  const [authors, setAuthors] = useState([]);
  const [authorSort, setAuthorSort] = useState(AUTHOR_SORT_DEFAULT);
  const [selectedAuthor, setSelectedAuthor] = useState(null);
  const [authorStocks, setAuthorStocks] = useState(null);
  const [hotPosts, setHotPosts] = useState([]);
  const [hotPlatform, setHotPlatform] = useState("all");
  const [hotTag, setHotTag] = useState("all");
  const [hotRange, setHotRange] = useState(null);
  const [rankPlatform, setRankPlatform] = useState("ths");
  const [rankBoard, setRankBoard] = useState("hot_day");
  const [hotStocks, setHotStocks] = useState([]);
  const [hotConcepts, setHotConcepts] = useState([]);
  const [signals, setSignals] = useState(null);
  const [signalSurgeOnly, setSignalSurgeOnly] = useState(false);
  const [signalDay, setSignalDay] = useState(null);
  const [runs, setRuns] = useState(null);
  const [loading, setLoading] = useState({ authors: false, hotPosts: false });
  const [error, setError] = useState("");
  const [postComments, setPostComments] = useState({});
  const [watches, setWatches] = useState([]);
  const [watchBusy, setWatchBusy] = useState({});
  const [watchChecking, setWatchChecking] = useState(false);

  const loadPostComments = useCallback(
    async (row) => {
      if (!row.symbol) return;
      const key = `${row.platform}:${row.post_id}`;
      if (postComments[key]) return;
      setPostComments((prev) => ({ ...prev, [key]: { loading: true, items: [] } }));
      try {
        const payload = await socialPostComments(row.symbol, row.post_id, {
          platform: row.platform,
          limit: 20,
        });
        setPostComments((prev) => ({ ...prev, [key]: { loading: false, items: payload.items || [] } }));
      } catch (err) {
        setPostComments((prev) => ({ ...prev, [key]: { loading: false, items: [], error: errorText(err) } }));
      }
    },
    [postComments]
  );

  const refreshAuthors = useCallback(async () => {
    setLoading((prev) => ({ ...prev, authors: true }));
    try {
      const payload = await socialAuthors({
        platform,
        limit: 50,
        sort: AUTHOR_SORT_API[authorSort.field],
        order: authorSort.order === "ascend" ? "asc" : "desc",
      });
      setAuthors(payload.items || []);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading((prev) => ({ ...prev, authors: false }));
    }
  }, [platform, authorSort]);

  const refreshWatches = useCallback(async () => {
    try {
      setWatches((await socialWatchList()).items || []);
    } catch (err) {
      setError(errorText(err));
    }
  }, []);

  const toggleWatch = useCallback(
    async (row) => {
      const key = `${row.platform}:${row.author_id}`;
      setWatchBusy((prev) => ({ ...prev, [key]: true }));
      try {
        if (row.watching) {
          await socialWatchRemove(row.platform, row.author_id);
          message.success(`已移出监听：${row.name || row.author_id}`);
        } else {
          await socialWatchAdd({
            platform: row.platform,
            author_id: row.author_id,
            author_name: row.name || "",
            profile_url: row.profile_url || "",
          });
          message.success(`已监听 ${row.name || row.author_id}，首次检查只建基线`);
        }
        await Promise.all([refreshAuthors(), refreshWatches()]);
      } catch (err) {
        setError(errorText(err));
      } finally {
        setWatchBusy((prev) => ({ ...prev, [key]: false }));
      }
    },
    [refreshAuthors, refreshWatches]
  );

  const removeWatched = useCallback(
    async (row) => {
      const key = `${row.platform}:${row.author_id}`;
      setWatchBusy((prev) => ({ ...prev, [key]: true }));
      try {
        await socialWatchRemove(row.platform, row.author_id);
        message.success(`已移出监听：${row.author_name || row.author_id}`);
        await Promise.all([refreshAuthors(), refreshWatches()]);
      } catch (err) {
        setError(errorText(err));
      } finally {
        setWatchBusy((prev) => ({ ...prev, [key]: false }));
      }
    },
    [refreshAuthors, refreshWatches]
  );

  const checkWatches = useCallback(async () => {
    setWatchChecking(true);
    try {
      const task = await socialWatchCheck();
      message.success(`已提交监听检查任务 #${task.task_id}，结果见任务中心`);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setWatchChecking(false);
    }
  }, []);
  const refreshRuns = useCallback(async () => {
    try {
      setRuns(await socialRuns());
    } catch (err) {
      setError(errorText(err));
    }
  }, []);

  useEffect(() => {
    refreshRuns();
  }, [refreshRuns]);

  const refreshHotPosts = useCallback(async () => {
    setLoading((prev) => ({ ...prev, hotPosts: true }));
    try {
      const params = { limit: 100 };
      if (hotPlatform !== "all") params.platform = hotPlatform;
      if (hotTag !== "all") params.tag = hotTag;
      if (hotRange) {
        params.since = hotRange[0].startOf("day").toISOString();
        params.until = hotRange[1].endOf("day").toISOString();
      }
      const payload = await socialHotPosts(params);
      setHotPosts(payload.items || []);
      // 未显式选择日期时采用后端默认窗口（最近交易日 → 当前），并回显在筛选器上。
      if (!hotRange && payload.since) {
        setHotRange([dayjs(payload.since), dayjs(payload.until)]);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading((prev) => ({ ...prev, hotPosts: false }));
    }
  }, [hotPlatform, hotTag, hotRange]);

  useEffect(() => {
    refreshHotPosts();
  }, [refreshHotPosts]);

  useEffect(() => {
    refreshAuthors();
  }, [refreshAuthors]);

  useEffect(() => {
    refreshWatches();
  }, [refreshWatches]);

  const refreshHot = useCallback(async () => {
    try {
      const [stocks, concepts] = await Promise.all([
        socialHotStocks({ platform: rankPlatform, board: rankBoard, limit: 100 }),
        socialHotConcepts({ platform: rankPlatform, board: rankBoard, limit: 12 }),
      ]);
      setHotStocks(stocks.items || []);
      setHotConcepts(concepts.items || []);
    } catch (err) {
      setError(errorText(err));
    }
  }, [rankPlatform, rankBoard]);

  useEffect(() => {
    refreshHot();
  }, [refreshHot]);

  const refreshSignals = useCallback(async () => {
    try {
      const params = { limit: 30 };
      if (signalSurgeOnly) params.surge = true;
      if (signalDay) params.date = signalDay;
      const payload = await socialSignals(params);
      setSignals(payload);
      if (!signalDay && payload.date) setSignalDay(payload.date);
    } catch (err) {
      setError(errorText(err));
    }
  }, [signalSurgeOnly, signalDay]);

  useEffect(() => {
    refreshSignals();
  }, [refreshSignals]);

  const authorColumns = useMemo(
    () => [
      { title: "评分排名", dataIndex: "rank", width: 90, render: (v) => v ?? "-" },
      {
        title: "博主",
        dataIndex: "name",
        render: (v, row) => (
          <Space>
            {row.profile_url ? (
              <Typography.Link
                href={row.profile_url}
                target="_blank"
                rel="noreferrer"
                strong
                onClick={(event) => event.stopPropagation()}
                title="打开平台主页"
              >
                {v}
              </Typography.Link>
            ) : (
              <Text strong>{v}</Text>
            )}
            <Tag color={TIER_COLORS[row.tier] || "default"}>{row.tier || "未评分"}</Tag>
          </Space>
        ),
      },
      {
        title: "粉丝数",
        dataIndex: "latest_fans",
        width: 120,
        sorter: true,
        sortDirections: ["descend", "ascend"],
        sortOrder: authorSort.field === "latest_fans" ? authorSort.order : null,
        render: (v) => (v === null || v === undefined ? "未知" : Number(v).toLocaleString()),
      },
      {
        title: "评分",
        dataIndex: "score",
        width: 100,
        sorter: true,
        sortDirections: ["descend", "ascend"],
        sortOrder: authorSort.field === "score" ? authorSort.order : null,
        render: (v) => fmt(v, 3),
      },
      {
        title: "命中广度",
        dataIndex: "breadth_score",
        width: 110,
        sorter: true,
        sortDirections: ["descend", "ascend"],
        sortOrder: authorSort.field === "breadth_score" ? authorSort.order : null,
        render: (v) => fmt(v, 3),
      },
      {
        title: "来源",
        dataIndex: "platform",
        width: 110,
        render: (v) => <Tag>{v === "taoguba" ? "淘股吧" : "同花顺"}</Tag>,
      },
      {
        title: "监听",
        width: 100,
        render: (_, row) => {
          const key = `${row.platform}:${row.author_id}`;
          return (
            <Button
              size="small"
              type={row.watching ? "default" : "primary"}
              loading={Boolean(watchBusy[key])}
              onClick={(event) => {
                event.stopPropagation();
                toggleWatch(row);
              }}
            >
              {row.watching ? "已监听" : "监听"}
            </Button>
          );
        },
      },
    ],
    [toggleWatch, watchBusy, authorSort]
  );

  const signalColumns = [
    {
      title: "排名",
      width: 65,
      render: (_, __, index) => (index < 3 ? <Text strong type="danger">{index + 1}</Text> : index + 1),
    },
    {
      title: "个股",
      dataIndex: "symbol",
      width: 140,
      render: (value, row) => <StockLink symbol={value} name={row.name} />,
    },
    {
      title: "热度",
      dataIndex: "heat",
      width: 90,
      sorter: (a, b) => a.heat - b.heat,
      render: (v) => fmt(v, 1),
    },
    {
      title: "环比",
      dataIndex: "heat_change",
      width: 90,
      render: (v) => {
        if (v === null || v === undefined) return "-";
        const pct = v * 100;
        return <Text type={pct >= 0 ? "danger" : "success"}>{pct >= 0 ? "+" : ""}{pct.toFixed(0)}%</Text>;
      },
    },
    {
      title: "历史 z",
      dataIndex: "heat_z",
      width: 80,
      render: (v) => (v === null || v === undefined ? <Text type="secondary">样本不足</Text> : fmt(v, 2)),
    },
    { title: "帖子", dataIndex: "posts", width: 70 },
    { title: "作者", dataIndex: "authors", width: 70 },
    {
      title: "阅读合计",
      dataIndex: "views",
      width: 110,
      render: (v) => Number(v || 0).toLocaleString(),
    },
    {
      title: "信号",
      dataIndex: "surge",
      width: 90,
      render: (v) =>
        v ? <Tag color="volcano">热度异动</Tag> : <Tag color="default">平稳</Tag>,
    },
  ];

  return (
    <div className="page-stack">
      <Title level={4} style={{ margin: 0 }}>社区舆情</Title>
      {error ? <Alert type="error" showIcon message={error} closable onClose={() => setError("")} /> : null}
      <HealthPanel runs={runs} />

      <Card
        title="个股热度信号"
        size="small"
        extra={
          <Space>
            <DatePicker
              size="small"
              allowClear={false}
              value={signalDay ? dayjs(signalDay) : null}
              onChange={(value) => setSignalDay(value ? value.format("YYYY-MM-DD") : null)}
            />
            <Segmented
              size="small"
              value={signalSurgeOnly ? "surge" : "all"}
              onChange={(value) => setSignalSurgeOnly(value === "surge")}
              options={[
                { label: "热度榜", value: "all" },
                { label: "只看异动", value: "surge" },
              ]}
            />
          </Space>
        }
      >
        <Table
          rowKey="symbol"
          size="small"
          dataSource={signals?.items || []}
          pagination={{ defaultPageSize: 10 }}
          locale={{
            emptyText: (
              <Empty description="暂无热度信号；等下一次社区采集聚合" />
            ),
          }}
          columns={signalColumns}
        />
      </Card>

      <Card
        title="人气个股榜"
        size="small"
        extra={
          <Space>
            <Segmented
              size="small"
              value={rankPlatform}
              onChange={(value) => {
                setRankPlatform(value);
                setRankBoard(RANK_BOARDS[value][0].value);
              }}
              options={[{ label: "同花顺", value: "ths" }, { label: "淘股吧", value: "taoguba" }]}
            />
            <Segmented
              size="small"
              value={rankBoard}
              onChange={setRankBoard}
              options={RANK_BOARDS[rankPlatform]}
            />
          </Space>
        }
      >
        <Row gutter={16}>
          <Col span={17}>
            <Table
              rowKey={(row) => `${row.platform}-${row.board}-${row.rank_date}-${row.symbol}`}
              size="small"
              dataSource={hotStocks}
              pagination={{ defaultPageSize: 10 }}
              locale={{ emptyText: <Empty description="暂无榜单数据，先跑一次舆情采集" /> }}
              columns={[
                { title: "排名", dataIndex: "rank", width: 65, render: (v) => (v <= 3 ? <Text strong type="danger">{v}</Text> : v) },
                { title: "代码", dataIndex: "symbol", width: 110 },
                { title: "名称", dataIndex: "name", width: 110, render: (value, row) => <StockLink symbol={row.symbol} name={value} showCode={false} /> },
                { title: "热度", dataIndex: "heat", width: 110, render: (v) => (v === null || v === undefined ? "-" : Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 })) },
                { title: "涨跌幅%", dataIndex: "change_pct", width: 100, render: (v) => (v === null || v === undefined ? "-" : Number(v).toFixed(2)) },
                { title: "排名变化", dataIndex: "rank_change", width: 100, render: (v) => (v === null || v === undefined ? "-" : v) },
                {
                  title: rankPlatform === "taoguba" ? "连续上榜" : "上榜标签",
                  width: 120,
                  render: (_, row) => (
                    rankPlatform === "taoguba"
                      ? (row.extra?.continuenum ?? "-")
                      : (row.extra?.popularity_tag || "-")
                  ),
                },
                {
                  title: "题材",
                  dataIndex: "concepts",
                  render: (v) => (
                    <Space size={[2, 4]} wrap>
                      {(v || []).slice(0, 4).map((item) => <Tag key={item}>{item}</Tag>)}
                    </Space>
                  ),
                },
              ]}
            />
          </Col>
          <Col span={7}>
            <Card title="题材热度" size="small">
              <Table
                rowKey="concept"
                size="small"
                dataSource={hotConcepts}
                pagination={false}
                columns={[
                  { title: "题材", dataIndex: "concept" },
                  { title: "上榜数", dataIndex: "stocks", width: 80 },
                  { title: "均排名", dataIndex: "avg_rank", width: 80 },
                ]}
                locale={{ emptyText: <Empty description="暂无题材统计" /> }}
              />
            </Card>
          </Col>
        </Row>
      </Card>

      <Card
        title="博主榜"
        size="small"
        extra={
          <Segmented
            size="small"
            value={platform}
            onChange={setPlatform}
            options={[{ label: "淘股吧", value: "taoguba" }, { label: "同花顺", value: "ths" }]}
          />
        }
      >
        <Table
          rowKey="author_id"
          size="small"
          loading={loading.authors}
          dataSource={authors}
          columns={authorColumns}
          pagination={false}
          scroll={{ x: 820 }}
          onChange={(_, __, sorter) => {
            const { field, order } = sorter || {};
            if (!field || !order || !AUTHOR_SORT_API[field]) {
              setAuthorSort(AUTHOR_SORT_DEFAULT);
              return;
            }
            setAuthorSort({ field, order });
          }}
          locale={{ emptyText: <Empty description="暂无评分数据，先跑 --task score" /> }}
          onRow={(row) => ({
            onClick: async () => {
              try {
                const stocks = await socialAuthorStocks(row.platform, row.author_id);
                setSelectedAuthor(row);
                setAuthorStocks(stocks);
              } catch (err) {
                setError(errorText(err));
              }
            },
          })}
        />
      </Card>

      <Card
        title="监听博主"
        size="small"
        extra={
          <Space>
            <Button size="small" onClick={refreshWatches}>刷新</Button>
            <Button
              size="small"
              type="primary"
              loading={watchChecking}
              disabled={watches.length === 0}
              onClick={checkWatches}
            >
              立即检查
            </Button>
          </Space>
        }
      >
        <Table
          rowKey={(row) => `${row.platform}:${row.author_id}`}
          size="small"
          dataSource={watches}
          pagination={{ defaultPageSize: 10, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="从博主榜点「监听」加入，首次检查只建基线" /> }}
          columns={[
            {
              title: "博主",
              dataIndex: "author_name",
              render: (value, row) => (
                <Space>
                  {row.profile_url ? (
                    <Typography.Link href={row.profile_url} target="_blank" rel="noreferrer" strong>
                      {value || row.author_id}
                    </Typography.Link>
                  ) : (
                    <Text strong>{value || row.author_id}</Text>
                  )}
                  <Tag>{row.platform === "taoguba" ? "淘股吧" : "同花顺"}</Tag>
                </Space>
              ),
            },
            {
              title: "状态",
              width: 110,
              render: (_, row) => {
                if (row.last_error) return <Tag color="red">失败</Tag>;
                if (!row.last_checked_at) return <Tag>待首检</Tag>;
                return <Tag color="green">{row.last_status === "empty" ? "无新帖" : "正常"}</Tag>;
              },
            },
            { title: "最近检查", dataIndex: "last_checked_at", width: 170, render: fmtTime },
            { title: "最近新帖", dataIndex: "last_new_at", width: 170, render: fmtTime },
            {
              title: "操作",
              width: 90,
              render: (_, row) => (
                <Button
                  size="small"
                  danger
                  loading={Boolean(watchBusy[`${row.platform}:${row.author_id}`])}
                  onClick={() => removeWatched(row)}
                >
                  移除
                </Button>
              ),
            },
          ]}
        />
      </Card>

      {selectedAuthor ? (
        <Card
          title={`作者个股能力 · ${selectedAuthor.name || selectedAuthor.author_id}`}
          size="small"
        >
          <Space direction="vertical" style={{ width: "100%" }} size={8}>
            <Space wrap>
              {Object.entries(authorStocks?.summary || {}).map(([signal, stat]) => (
                <Tag key={signal} color={signal === "holding" ? "red" : "blue"}>
                  {signal === "holding" ? "持仓声明" : "关注讨论"} {stat.stocks} 只 ·
                  5日胜率 {stat.win_rate_5 === null || stat.win_rate_5 === undefined ? "-" : `${(stat.win_rate_5 * 100).toFixed(0)}%`} ·
                  20日胜率 {stat.win_rate_20 === null || stat.win_rate_20 === undefined ? "-" : `${(stat.win_rate_20 * 100).toFixed(0)}%`}
                </Tag>
              ))}
            </Space>
            <Table
              rowKey={(row) => `${row.symbol}-${row.signal}`}
              size="small"
              dataSource={authorStocks?.items || []}
              pagination={{ defaultPageSize: 8 }}
              locale={{ emptyText: <Empty description="该作者暂无个股信号" /> }}
              columns={[
                { title: "股票", dataIndex: "symbol", width: 115, render: (value) => <StockLink symbol={value} showCode={false} /> },
                {
                  title: "信号",
                  dataIndex: "signal",
                  width: 90,
                  render: (v) => <Tag color={v === "holding" ? "red" : "blue"}>{v === "holding" ? "持仓" : "关注"}</Tag>,
                },
                { title: "首次", dataIndex: "first_seen", width: 110 },
                { title: "命中", dataIndex: "hits", width: 70 },
                {
                  title: "5日收益",
                  width: 100,
                  render: (_, row) => {
                    const v = row.returns?.["5"];
                    return v === null || v === undefined ? "-" : <Text type={v > 0 ? "danger" : "success"}>{(v * 100).toFixed(2)}%</Text>;
                  },
                },
                {
                  title: "20日收益",
                  width: 100,
                  render: (_, row) => {
                    const v = row.returns?.["20"];
                    return v === null || v === undefined ? "-" : <Text type={v > 0 ? "danger" : "success"}>{(v * 100).toFixed(2)}%</Text>;
                  },
                },
              ]}
            />
          </Space>
        </Card>
      ) : null}

      <Card
        title="热门帖子"
        size="small"
        extra={
          <Space wrap>
            <DatePicker.RangePicker
              size="small"
              allowClear={false}
              format="YYYY-MM-DD"
              value={hotRange}
              onChange={(value) => setHotRange(value && value[0] && value[1] ? value : null)}
              disabledDate={(current) => current && current > dayjs().endOf("day")}
            />
            <Segmented
              size="small"
              value={hotTag}
              onChange={setHotTag}
              options={[
                { label: "全部标签", value: "all" },
                { label: "复盘", value: "复盘" },
                { label: "实盘讨论", value: "实盘讨论" },
              ]}
            />
            <Segmented
              size="small"
              value={hotPlatform}
              onChange={setHotPlatform}
              options={[
                { label: "全部", value: "all" },
                { label: "淘股吧", value: "taoguba" },
                { label: "同花顺", value: "ths" },
              ]}
            />
          </Space>
        }
      >
        {loading.hotPosts ? (
          <Text type="secondary">帖子加载中…</Text>
        ) : (
          <SocialPostList
            posts={hotPosts}
            comments={postComments}
            loadComments={loadPostComments}
            emptyText="所选时段暂无热门帖子，可放宽日期或先跑一次社区采集"
            pageSize={20}
          />
        )}
      </Card>
      <Text type="secondary">
        数据来自公开社区页面，仅用于本地研究；PIT 口径按帖子发布时间，不构成投资建议。
      </Text>
    </div>
  );
}
