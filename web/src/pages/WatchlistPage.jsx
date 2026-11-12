import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert,
  AutoComplete,
  Button,
  Card,
  Empty,
  Input,
  Modal,
  Popconfirm,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";

const CONCLUSION_COLOR = { 关注: "red", 观望: "gold", 回避: "green" };
const SOURCE_LABELS = {
  daily: "日线行情",
  signal: "策略信号",
  decision: "决策报告",
  news: "近 7 日新闻",
  llm: "LLM 分析",
};

function pctText(value) {
  if (value === null || value === undefined) {
    return "—";
  }
  const pct = value * 100;
  return `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function pctColor(value) {
  if (value === null || value === undefined) {
    return "secondary";
  }
  if (value > 0) {
    return "danger";
  }
  if (value < 0) {
    return "success";
  }
  return "secondary";
}

function conclusionTag(value) {
  if (!value) {
    return <Typography.Text type="secondary">—</Typography.Text>;
  }
  return <Tag color={CONCLUSION_COLOR[value] || "default"}>{value}</Tag>;
}

function SignalCell({ signal }) {
  if (!signal) {
    return <Typography.Text type="secondary">未入选</Typography.Text>;
  }
  return (
    <Space direction="vertical" size={0}>
      <Tag color="blue">{signal.strategy_name || `策略 ${signal.strategy_id}`}</Tag>
      <Typography.Text style={{ fontSize: 12 }}>
        #{signal.rank} · 分数 {signal.score?.toFixed(4) ?? "—"} · {signal.trade_date || "—"}
      </Typography.Text>
    </Space>
  );
}

function DecisionCell({ decision }) {
  if (!decision) {
    return <Typography.Text type="secondary">无决策卡片</Typography.Text>;
  }
  const levels = decision.levels || {};
  const parts = [];
  if (levels.entry !== null && levels.entry !== undefined) {
    parts.push(`入 ${levels.entry}`);
  }
  if (levels.stop !== null && levels.stop !== undefined) {
    parts.push(`损 ${levels.stop}`);
  }
  if (levels.target !== null && levels.target !== undefined) {
    parts.push(`标 ${levels.target}`);
  }
  return (
    <Space direction="vertical" size={0}>
      <Space size={4}>
        {conclusionTag(decision.conclusion)}
        <Typography.Text style={{ fontSize: 12 }}>
          {decision.trade_date || "—"} · {decision.trend || "趋势未知"}
        </Typography.Text>
      </Space>
      {parts.length ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {parts.join(" · ")}
        </Typography.Text>
      ) : null}
    </Space>
  );
}

function NewsCell({ news }) {
  if (!news || !news.count_7d) {
    return <Typography.Text type="secondary">近 7 日无个股新闻</Typography.Text>;
  }
  const title = news.latest_title || "（无标题）";
  const when = news.latest_at ? dayjs(news.latest_at).format("MM-DD HH:mm") : "";
  return (
    <Space direction="vertical" size={0}>
      <Tag color="purple">{news.count_7d} 条</Tag>
      <Tooltip title={title}>
        <Typography.Text ellipsis style={{ maxWidth: 240, fontSize: 12 }}>
          {when} {title}
        </Typography.Text>
      </Tooltip>
    </Space>
  );
}

function LlmCell({ llm }) {
  if (!llm) {
    return <Typography.Text type="secondary">—</Typography.Text>;
  }
  if (llm.status === "ok" && llm.conclusion) {
    return (
      <Space direction="vertical" size={0}>
        {conclusionTag(llm.conclusion)}
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {llm.trade_date || "—"}
        </Typography.Text>
      </Space>
    );
  }
  return (
    <Space direction="vertical" size={0}>
      <Tag>{llm.status}</Tag>
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {llm.trade_date || "—"}
      </Typography.Text>
    </Space>
  );
}

export default function WatchlistPage() {
  const [data, setData] = useState({ as_of: "", items: [], missing: [] });
  const [loading, setLoading] = useState(false);
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState([]);
  const [note, setNote] = useState("");
  const [adding, setAdding] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [importing, setImporting] = useState(false);
  const [importResult, setImportResult] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const payload = await api.get("/api/watchlist");
      setData(payload || { as_of: "", items: [], missing: [] });
    } catch (error) {
      message.error(`加载自选股失败：${errorText(error)}`);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    const text = query.trim();
    if (!text) {
      setHits([]);
      return undefined;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      api
        .get("/api/symbols/search", { q: text, limit: 20 })
        .then((rows) => {
          if (!cancelled) {
            setHits(rows || []);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setHits([]);
          }
        });
    }, 300);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [query]);

  const options = useMemo(
    () =>
      hits.map((hit) => ({
        value: hit.symbol,
        label: (
          <Space>
            <Typography.Text strong>{hit.symbol}</Typography.Text>
            <span>{hit.name}</span>
            <Tag>{hit.board || "—"}</Tag>
          </Space>
        ),
      })),
    [hits]
  );

  const add = async () => {
    const symbol = query.trim();
    if (!symbol) {
      message.warning("请输入代码或名称");
      return;
    }
    setAdding(true);
    try {
      const payload = await api.post("/api/watchlist", {
        symbol,
        note: note.trim() ? note.trim() : null,
      });
      message.success(payload.created ? `已加入自选：${payload.symbol}` : `已更新备注：${payload.symbol}`);
      setQuery("");
      setNote("");
      setHits([]);
      await load();
    } catch (error) {
      message.error(`添加失败：${errorText(error)}`);
    } finally {
      setAdding(false);
    }
  };

  const remove = async (symbol) => {
    try {
      await api.del(`/api/watchlist/${encodeURIComponent(symbol)}`);
      message.success(`已移除 ${symbol}`);
      await load();
    } catch (error) {
      message.error(`移除失败：${errorText(error)}`);
    }
  };

  const submitImport = async () => {
    if (!importText.trim()) {
      message.warning("请粘贴代码或名称");
      return;
    }
    setImporting(true);
    try {
      const payload = await api.post("/api/watchlist/import", { text: importText });
      setImportResult(payload);
      message.success(
        `导入完成：新增 ${payload.added.length} · 已存在 ${payload.existing.length}`
      );
      await load();
    } catch (error) {
      message.error(`导入失败：${errorText(error)}`);
    } finally {
      setImporting(false);
    }
  };

  const columns = [
    {
      title: "代码 / 名称",
      width: 180,
      render: (_, record) => (
        <Space direction="vertical" size={0}>
          <Space size={4}>
            <Typography.Text strong>{record.symbol}</Typography.Text>
            <Tag>{record.board || "—"}</Tag>
          </Space>
          <Typography.Text>{record.name}</Typography.Text>
          {record.note ? (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              备注：{record.note}
            </Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: "最新价",
      width: 110,
      render: (_, record) => (
        <Space direction="vertical" size={0}>
          <Typography.Text strong>
            {record.close === null || record.close === undefined
              ? "—"
              : record.close.toFixed(2)}
          </Typography.Text>
          <Typography.Text type={pctColor(record.pct_change)} style={{ fontSize: 12 }}>
            {pctText(record.pct_change)}
          </Typography.Text>
        </Space>
      ),
    },
    { title: "策略信号", width: 220, render: (_, record) => <SignalCell signal={record.signal} /> },
    {
      title: "决策结论",
      width: 190,
      render: (_, record) => <DecisionCell decision={record.decision} />,
    },
    { title: "近 7 日新闻", width: 250, render: (_, record) => <NewsCell news={record.news} /> },
    { title: "LLM", width: 110, render: (_, record) => <LlmCell llm={record.llm} /> },
    {
      title: "操作",
      width: 80,
      render: (_, record) => (
        <Popconfirm title={`从自选移除 ${record.symbol}？`} onConfirm={() => remove(record.symbol)}>
          <Button size="small" danger type="link">
            移除
          </Button>
        </Popconfirm>
      ),
    },
  ];

  const missing = data.missing || [];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Card
        size="small"
        title={
          <Space>
            <span>自选股</span>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              参考交易日 {data.as_of || "—"} · {data.items.length} 只
            </Typography.Text>
          </Space>
        }
        extra={
          <Space>
            <Button size="small" onClick={load} loading={loading}>
              刷新
            </Button>
            <Button
              size="small"
              onClick={() => {
                setImportResult(null);
                setImportOpen(true);
              }}
            >
              批量导入
            </Button>
          </Space>
        }
      >
        <Space wrap align="center">
          <AutoComplete
            value={query}
            options={options}
            onChange={(value) => setQuery(value)}
            onSelect={(value) => setQuery(value)}
            style={{ width: 300 }}
          >
            <Input
              placeholder="输入代码 / 名称 / 别名"
              onPressEnter={add}
              allowClear
            />
          </AutoComplete>
          <Input
            value={note}
            onChange={(event) => setNote(event.target.value)}
            placeholder="备注（可选）"
            style={{ width: 220 }}
            maxLength={200}
            onPressEnter={add}
          />
          <Button type="primary" loading={adding} onClick={add}>
            添加
          </Button>
        </Space>
        {missing.length ? (
          <Alert
            style={{ marginTop: 12 }}
            type="warning"
            showIcon
            message={`以下来源暂无数据：${missing
              .map((key) => SOURCE_LABELS[key] || key)
              .join("、")}`}
            description="卡片会保留其余来源；缺失项显示为 — 或 0。"
          />
        ) : null}
      </Card>

      <Card size="small">
        <Table
          size="small"
          rowKey="symbol"
          loading={loading}
          dataSource={data.items}
          columns={columns}
          pagination={false}
          scroll={{ x: 1200 }}
          locale={{
            emptyText: (
              <Empty
                description={
                  <Space direction="vertical" size={4}>
                    <span>自选股为空</span>
                    <Typography.Text type="secondary">
                      用上方搜索添加单只，或点「批量导入」粘贴代码清单
                    </Typography.Text>
                  </Space>
                }
              />
            ),
          }}
        />
      </Card>

      <Modal
        title="批量导入自选股"
        open={importOpen}
        onCancel={() => setImportOpen(false)}
        onOk={submitImport}
        okText="导入"
        confirmLoading={importing}
        width={620}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            支持换行、逗号、空格分隔；可粘贴 <code>600000</code>、<code>600000.SH</code>、
            <code>SH600000</code>、名称或别名。名称必须精确匹配，重名会提示候选。
          </Typography.Text>
          <Input.TextArea
            rows={8}
            value={importText}
            onChange={(event) => setImportText(event.target.value)}
            placeholder={"600000.SH\n浦发银行\n000001, 600519"}
          />
          {importResult ? (
            <Space direction="vertical" size={6} style={{ width: "100%" }}>
              <Typography.Text>
                新增 {importResult.added.length} 只 · 已存在 {importResult.existing.length} 只
              </Typography.Text>
              {importResult.unknown.length ? (
                <Alert
                  type="warning"
                  showIcon
                  message={`未识别：${importResult.unknown.join("、")}`}
                />
              ) : null}
              {importResult.ambiguous.length ? (
                <Alert
                  type="warning"
                  showIcon
                  message="存在重名，需改用代码"
                  description={importResult.ambiguous
                    .map((item) => `${item.token} → ${item.candidates.join(" / ")}`)
                    .join("；")}
                />
              ) : null}
            </Space>
          ) : null}
        </Space>
      </Modal>
    </Space>
  );
}
