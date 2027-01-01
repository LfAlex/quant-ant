import { useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Empty,
  Input,
  List,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from "antd";
import dayjs from "dayjs";
import { api, compactParams, errorText } from "../api.js";
import StockLink from "../components/StockLink.jsx";
import StockSearch from "../components/StockSearch.jsx";

const CONCLUSION_COLOR = { 关注: "red", 观望: "gold", 回避: "green" };
const SOURCE_LABELS = {
  daily: "日线行情",
  signal: "策略信号",
  decision: "决策报告",
  news: "近 7 日新闻",
  llm: "LLM 分析",
};

function pctText(value) {
  if (value === null || value === undefined) return "—";
  const pct = value * 100;
  return `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function pctColor(value) {
  if (value === null || value === undefined) return "secondary";
  if (value > 0) return "danger";
  if (value < 0) return "success";
  return "secondary";
}

function conclusionTag(value) {
  return value ? (
    <Tag color={CONCLUSION_COLOR[value] || "default"}>{value}</Tag>
  ) : (
    <Typography.Text type="secondary">—</Typography.Text>
  );
}

function SignalCell({ signal }) {
  if (!signal) return <Typography.Text type="secondary">未入选</Typography.Text>;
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
  if (!decision) return <Typography.Text type="secondary">无决策卡片</Typography.Text>;
  const levels = decision.levels || {};
  const parts = [];
  if (levels.entry !== null && levels.entry !== undefined) parts.push(`入 ${levels.entry}`);
  if (levels.stop !== null && levels.stop !== undefined) parts.push(`损 ${levels.stop}`);
  if (levels.target !== null && levels.target !== undefined) parts.push(`标 ${levels.target}`);
  return (
    <Space direction="vertical" size={0}>
      <Space size={4}>
        {conclusionTag(decision.conclusion)}
        <Typography.Text style={{ fontSize: 12 }}>
          {decision.trade_date || "—"} · {decision.trend || "趋势未知"}
        </Typography.Text>
      </Space>
      {parts.length ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }} title={levels.basis}>
          {parts.join(" · ")}
        </Typography.Text>
      ) : null}
    </Space>
  );
}

function NewsCell({ news }) {
  if (!news?.count_7d) return <Typography.Text type="secondary">近 7 日无个股新闻</Typography.Text>;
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
  if (!llm) return <Typography.Text type="secondary">—</Typography.Text>;
  return (
    <Space direction="vertical" size={0}>
      {llm.status === "ok" && llm.conclusion ? conclusionTag(llm.conclusion) : <Tag>{llm.status}</Tag>}
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
        {llm.trade_date || "—"}
      </Typography.Text>
    </Space>
  );
}

export default function WatchlistPage() {
  const navigate = useNavigate();
  const [data, setData] = useState({ as_of: "", items: [], missing: [], groups: [] });
  const [groupId, setGroupId] = useState(null);
  const [loading, setLoading] = useState(false);
  const [note, setNote] = useState("");
  const [importOpen, setImportOpen] = useState(false);
  const [groupOpen, setGroupOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [previewing, setPreviewing] = useState(false);
  const previewFile = async (event) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    if (file.size > 4000000) return message.error("文件不能超过 4 MB");
    setPreviewing(true);
    setImportText("");
    setImportResult(null);
    try {
      const encoded = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(",")[1]);
        reader.onerror = reject;
        reader.readAsDataURL(file);
      });
      const kind = file.name.toLowerCase().split(".").pop().replace(/^jpg$/, "jpeg");
      const result = await api.post("/api/watchlist/import/preview", { kind, encoded });
      setImportText(result.text);
      message.info("请逐项核对候选，点击确认后才会导入。");
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setPreviewing(false);
    }
  };
  const [importing, setImporting] = useState(false);
  const [importResult, setImportResult] = useState(null);
  const [newGroupName, setNewGroupName] = useState("");
  const [draftNames, setDraftNames] = useState({});

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const payload = await api.get("/api/watchlist", compactParams({ group_id: groupId }));
      setData(payload || { as_of: "", items: [], missing: [], groups: [] });
      if (groupId === null && payload?.group_id) setGroupId(payload.group_id);
    } catch (error) {
      message.error(`加载自选股失败：${errorText(error)}`);
    } finally {
      setLoading(false);
    }
  }, [groupId]);

  useEffect(() => {
    load();
  }, [load]);

  const add = useCallback(
    async (hit) => {
      try {
        const payload = await api.post("/api/watchlist", {
          symbol: hit.symbol,
          note: note.trim() || null,
          group_id: groupId,
        });
        message.success(`${payload.created ? "已加入" : "已在"}当前分组：${hit.name} ${hit.symbol}`);
        setNote("");
        await load();
      } catch (error) {
        message.error(`添加失败：${errorText(error)}`);
        throw error;
      }
    },
    [groupId, note, load]
  );

  const remove = async (symbol) => {
    try {
      await api.del(`/api/watchlist/${encodeURIComponent(symbol)}?group_id=${groupId}`);
      message.success(`已从当前分组移除 ${symbol}`);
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
      const payload = await api.post("/api/watchlist/import", {
        text: importText,
        group_id: groupId,
      });
      setImportResult(payload);
      message.success(`导入完成：新增 ${payload.added.length} · 已存在 ${payload.existing.length}`);
      await load();
    } catch (error) {
      message.error(`导入失败：${errorText(error)}`);
    } finally {
      setImporting(false);
    }
  };

  const createGroup = async () => {
    if (!newGroupName.trim()) return;
    try {
      const group = await api.post("/api/watchlist/groups", { name: newGroupName.trim() });
      setNewGroupName("");
      setGroupId(group.group_id);
      message.success(`已创建分组 ${group.name}`);
    } catch (error) {
      message.error(`创建分组失败：${errorText(error)}`);
    }
  };

  const renameGroup = async (id) => {
    try {
      await api.post(`/api/watchlist/groups/${id}/rename`, { name: draftNames[id] });
      message.success("分组已重命名");
      await load();
    } catch (error) {
      message.error(`重命名失败：${errorText(error)}`);
    }
  };

  const deleteGroup = async (id, action) => {
    try {
      await api.post(`/api/watchlist/groups/${id}/delete`, { action });
      message.success(action === "move" ? "股票已移到默认分组，分组已删除" : "分组及组内自选已移除");
      setGroupId(null);
    } catch (error) {
      message.error(`删除分组失败：${errorText(error)}`);
    }
  };

  const columns = [
    {
      title: "股票",
      width: 190,
      render: (_, record) => (
        <Space direction="vertical" size={2}>
          <Space size={4}>
            <StockLink symbol={record.symbol} name={record.name} />
            <Tag>{record.board || "—"}</Tag>
          </Space>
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
          <Typography.Text strong>{record.close == null ? "—" : record.close.toFixed(2)}</Typography.Text>
          <Typography.Text type={pctColor(record.pct_change)} style={{ fontSize: 12 }}>
            {pctText(record.pct_change)}
          </Typography.Text>
        </Space>
      ),
    },
    { title: "策略信号", width: 220, render: (_, record) => <SignalCell signal={record.signal} /> },
    { title: "决策结论", width: 190, render: (_, record) => <DecisionCell decision={record.decision} /> },
    { title: "近 7 日新闻", width: 250, render: (_, record) => <NewsCell news={record.news} /> },
    { title: "LLM", width: 110, render: (_, record) => <LlmCell llm={record.llm} /> },
    {
      title: "操作",
      width: 80,
      render: (_, record) => (
        <Popconfirm title={`从当前分组移除 ${record.name} ${record.symbol}？`} onConfirm={() => remove(record.symbol)}>
          <Button size="small" danger type="link">移除</Button>
        </Popconfirm>
      ),
    },
  ];

  const missing = data.missing || [];
  const groups = data.groups || [];

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      <Card
        size="small"
        title={
          <Space>
            <span>自选股</span>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              参考交易日 {data.as_of || "—"} · 当前分组 {data.items.length} 只
            </Typography.Text>
          </Space>
        }
        extra={
          <Space>
            <Button size="small" onClick={load} loading={loading}>刷新</Button>
            <Button size="small" onClick={() => setGroupOpen(true)}>管理分组</Button>
            <Button size="small" onClick={() => { setImportResult(null); setImportOpen(true); }}>批量导入</Button>
          </Space>
        }
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Space wrap align="center">
            <Select
              value={groupId}
              style={{ width: 180 }}
              options={groups.map((group) => ({
                value: group.group_id,
                label: `${group.name} (${group.item_count})`,
              }))}
              onChange={setGroupId}
            />
            <StockSearch
              onSelect={(hit) => navigate(`/stocks/${encodeURIComponent(hit.symbol)}`)}
              onAdd={add}
              addLabel="加入当前分组"
            />
            <Input
              value={note}
              onChange={(event) => setNote(event.target.value)}
              placeholder="添加时备注（可选）"
              style={{ width: 200 }}
              maxLength={200}
            />
          </Space>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            点击搜索结果查看个股行情；点击“加入当前分组”才会添加，同一股票可属于多个分组。
          </Typography.Text>
        </Space>
        {missing.length ? (
          <Alert
            style={{ marginTop: 12 }}
            type="warning"
            showIcon
            message={`以下来源暂无数据：${missing.map((key) => SOURCE_LABELS[key] || key).join("、")}`}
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
          locale={{ emptyText: <Empty description="当前分组暂无自选股，请先搜索并手动添加" /> }}
        />
      </Card>

      <Modal
        title="批量导入到当前分组"
        open={importOpen}
        onCancel={() => setImportOpen(false)}
        onOk={submitImport}
        okText="确认导入"
        okButtonProps={{ disabled: previewing || !importText.trim() }}
        cancelButtonProps={{ disabled: previewing }}
        closable={!previewing}
        maskClosable={!previewing}
        keyboard={!previewing}
        confirmLoading={importing}
        width={620}
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            支持代码、中文名或别名；重名需改用代码。导入目标为当前选中的分组。
          </Typography.Text>
          <input type="file" aria-label="预览 Excel 或截图" accept=".xlsx,.png,.jpg,.jpeg"
            disabled={previewing || importing} onChange={previewFile} />
          {previewing && <Typography.Text>正在解析候选…</Typography.Text>}
          <Input.TextArea
            disabled={previewing}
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
                <Alert type="warning" showIcon message={`未识别：${importResult.unknown.join("、")}`} />
              ) : null}
              {importResult.ambiguous.length ? (
                <Alert
                  type="warning"
                  showIcon
                  message="存在重名，需改用代码"
                  description={importResult.ambiguous.map((item) => `${item.token} → ${item.candidates.join(" / ")}`).join("；")}
                />
              ) : null}
            </Space>
          ) : null}
        </Space>
      </Modal>

      <Modal title="管理自选分组" open={groupOpen} onCancel={() => setGroupOpen(false)} footer={null} width={680}>
        <Space direction="vertical" size={16} style={{ width: "100%" }}>
          <Space.Compact style={{ width: "100%" }}>
            <Input
              value={newGroupName}
              onChange={(event) => setNewGroupName(event.target.value)}
              placeholder="新分组名称"
              maxLength={64}
              onPressEnter={createGroup}
            />
            <Button type="primary" onClick={createGroup}>创建分组</Button>
          </Space.Compact>
          <List
            dataSource={groups}
            renderItem={(group) => (
              <List.Item
                actions={group.is_default ? [] : [
                  <Button key="rename" size="small" onClick={() => renameGroup(group.group_id)}>保存名称</Button>,
                  <Popconfirm key="move" title="组内股票移到默认分组后删除此分组？" onConfirm={() => deleteGroup(group.group_id, "move")}>
                    <Button size="small">移到默认并删组</Button>
                  </Popconfirm>,
                  <Popconfirm key="remove" title="组内自选关系将一并移除，确认？" onConfirm={() => deleteGroup(group.group_id, "remove")}>
                    <Button size="small" danger>移除股票并删组</Button>
                  </Popconfirm>,
                ]}
              >
                {group.is_default ? (
                  <Space><Tag color="blue">默认</Tag><Typography.Text>{group.name}</Typography.Text><Typography.Text type="secondary">不可删除</Typography.Text></Space>
                ) : (
                  <Input
                    value={draftNames[group.group_id] ?? group.name}
                    maxLength={64}
                    onChange={(event) => setDraftNames((old) => ({ ...old, [group.group_id]: event.target.value }))}
                    style={{ maxWidth: 240 }}
                  />
                )}
              </List.Item>
            )}
          />
        </Space>
      </Modal>
    </Space>
  );
}
