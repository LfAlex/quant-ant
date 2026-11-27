import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Input,
  Row,
  Segmented,
  Space,
  Statistic,
  Table,
  Tag,
  Typography,
} from "antd";
import { errorText, socialAuthorDetail, socialAuthors, socialRuns, socialStockHeat, socialStockPosts } from "../api.js";

const { Text, Title } = Typography;

const TIER_COLORS = { A: "green", B: "blue", C: "default" };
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
  const [symbol, setSymbol] = useState("000001.SZ");
  const [committedSymbol, setCommittedSymbol] = useState("000001.SZ");
  const [authors, setAuthors] = useState([]);
  const [posts, setPosts] = useState([]);
  const [heat, setHeat] = useState([]);
  const [runs, setRuns] = useState(null);
  const [loading, setLoading] = useState({ authors: false, posts: false });
  const [error, setError] = useState("");

  const refreshAuthors = useCallback(async () => {
    setLoading((prev) => ({ ...prev, authors: true }));
    try {
      setAuthors((await socialAuthors({ platform, limit: 50 })).items || []);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading((prev) => ({ ...prev, authors: false }));
    }
  }, [platform]);

  const refreshStock = useCallback(async () => {
    setLoading((prev) => ({ ...prev, posts: true }));
    try {
      const [postPayload, heatPayload, runsPayload] = await Promise.all([
        socialStockPosts(committedSymbol, { limit: 50 }),
        socialStockHeat(committedSymbol),
        socialRuns(),
      ]);
      setPosts(postPayload.items || []);
      setHeat(heatPayload.items || []);
      setRuns(runsPayload);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading((prev) => ({ ...prev, posts: false }));
    }
  }, [committedSymbol]);

  useEffect(() => {
    refreshAuthors();
  }, [refreshAuthors]);

  useEffect(() => {
    refreshStock();
  }, [refreshStock]);

  const authorColumns = useMemo(
    () => [
      { title: "排名", dataIndex: "rank", width: 70, render: (v) => v ?? "-" },
      {
        title: "博主",
        dataIndex: "name",
        render: (v, row) => (
          <Space>
            <Text strong>{v}</Text>
            <Tag color={TIER_COLORS[row.tier] || "default"}>{row.tier || "未评分"}</Tag>
          </Space>
        ),
      },
      {
        title: "粉丝数",
        dataIndex: "latest_fans",
        width: 120,
        render: (v) => (v === null || v === undefined ? "未知" : Number(v).toLocaleString()),
      },
      { title: "评分", dataIndex: "score", width: 100, render: (v) => fmt(v, 3) },
      { title: "命中广度", dataIndex: "breadth_score", width: 110, render: (v) => fmt(v, 3) },
      {
        title: "来源",
        dataIndex: "platform",
        width: 110,
        render: (v) => <Tag>{v === "taoguba" ? "淘股吧" : "同花顺"}</Tag>,
      },
    ],
    []
  );

  const postColumns = useMemo(
    () => [
      { title: "时间", dataIndex: "published_at", width: 180, render: (v) => (v ? String(v).slice(0, 16).replace("T", " ") : "-") },
      {
        title: "标题",
        dataIndex: "title",
        render: (v, row) => (
          <a href={row.url} target="_blank" rel="noreferrer">{v || "(无标题)"}</a>
        ),
      },
      { title: "作者", dataIndex: "author_id", width: 120 },
      { title: "阅读", dataIndex: "view_count", width: 90, render: (v) => v ?? "-" },
      { title: "回复", dataIndex: "reply_count", width: 90, render: (v) => v ?? "-" },
    ],
    []
  );

  const heatColumns = [
    { title: "日期", dataIndex: "date" },
    { title: "帖子数", dataIndex: "posts" },
    { title: "参与作者", dataIndex: "authors" },
    { title: "阅读合计", dataIndex: "views" },
  ];

  return (
    <div className="page-stack">
      <Title level={4} style={{ margin: 0 }}>社区舆情</Title>
      {error ? <Alert type="error" showIcon message={error} closable onClose={() => setError("")} /> : null}
      <HealthPanel runs={runs} />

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
          locale={{ emptyText: <Empty description="暂无评分数据，先跑 --task score" /> }}
          onRow={(row) => ({
            onClick: async () => {
              try {
                const detail = await socialAuthorDetail(row.platform, row.author_id);
                setPosts(detail.posts || []);
              } catch (err) {
                setError(errorText(err));
              }
            },
          })}
        />
      </Card>

      <Card
        title="个股热帖"
        size="small"
        extra={
          <Space>
            <Input
              size="small"
              style={{ width: 160 }}
              value={symbol}
              onChange={(event) => setSymbol(event.target.value)}
              onPressEnter={() => setCommittedSymbol(symbol.trim())}
              placeholder="股票代码"
            />
            <Button size="small" onClick={() => setCommittedSymbol(symbol.trim())}>查询</Button>
          </Space>
        }
      >
        <Row gutter={16}>
          <Col span={16}>
            <Table
              rowKey="post_id"
              size="small"
              loading={loading.posts}
              dataSource={posts}
              columns={postColumns}
              pagination={{ pageSize: 10 }}
              locale={{ emptyText: <Empty description="暂无讨论" /> }}
            />
          </Col>
          <Col span={8}>
            <Table rowKey="date" size="small" dataSource={heat} columns={heatColumns} pagination={false} />
          </Col>
        </Row>
      </Card>
      <Text type="secondary">
        数据来自公开社区页面，仅用于本地研究；PIT 口径按帖子发布时间，不构成投资建议。
      </Text>
    </div>
  );
}
