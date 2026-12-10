import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Button,
  Card,
  Collapse,
  DatePicker,
  Descriptions,
  Divider,
  Drawer,
  Empty,
  Form,
  Input,
  List,
  Modal,
  Popconfirm,
  Select,
  Space,
  Spin,
  Table,
  Tabs,
  Tag,
  Typography,
  message,
} from "antd";
import {
  DeleteOutlined,
  EditOutlined,
  FileTextOutlined,
  PlusOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import dayjs from "dayjs";
import {
  archiveDecision,
  errorText,
  researchArchive,
  researchArchives,
  researchNoteCreate,
  researchNoteDelete,
  researchNoteUpdate,
  researchNotes,
} from "../api.js";
import StockLink from "../components/StockLink.jsx";
import useLatestTradeDate from "../hooks/useLatestTradeDate.js";

const { Text, Title } = Typography;

const CONCLUSION_COLORS = { 关注: "green", 观望: "blue", 回避: "red" };
const TYPE_COLORS = {
  decision: "blue",
  strategy: "purple",
  backtest: "geekblue",
  signal: "cyan",
  stock: "gold",
};

function formatStamp(value) {
  if (!value) return "-";
  const parsed = dayjs(value);
  return parsed.isValid() ? parsed.format("MM-DD HH:mm") : String(value);
}

function statusColor(type) {
  return TYPE_COLORS[type] || "default";
}

export default function ResearchPage() {
  const [tab, setTab] = useState("notes");

  const [notes, setNotes] = useState({ items: [], tags: [] });
  const [notesLoading, setNotesLoading] = useState(true);
  const [noteQuery, setNoteQuery] = useState({ q: "", tag: undefined });
  const [notePreview, setNotePreview] = useState(null);

  const [archives, setArchives] = useState({ items: [], types: {} });
  const [archivesLoading, setArchivesLoading] = useState(true);
  const [archiveQuery, setArchiveQuery] = useState({ type: undefined, q: "" });
  const [detail, setDetail] = useState(null);
  // 补归档默认对准最近一个有数据的交易日，而不是自然日当天。
  const { tradeDate: archiveDay, setTradeDate: setArchiveDay } = useLatestTradeDate(undefined, { dataOnly: true });
  const [archiving, setArchiving] = useState(false);

  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [editorArchive, setEditorArchive] = useState(null);
  const [saving, setSaving] = useState(false);
  const [form] = Form.useForm();

  const loadNotes = useCallback(async () => {
    setNotesLoading(true);
    try {
      setNotes(await researchNotes({ q: noteQuery.q, tag: noteQuery.tag, limit: 100 }));
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setNotesLoading(false);
    }
  }, [noteQuery]);

  const loadArchives = useCallback(async () => {
    setArchivesLoading(true);
    try {
      setArchives(await researchArchives({ type: archiveQuery.type, q: archiveQuery.q, limit: 100 }));
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setArchivesLoading(false);
    }
  }, [archiveQuery]);

  useEffect(() => {
    loadNotes();
  }, [loadNotes]);

  useEffect(() => {
    loadArchives();
  }, [loadArchives]);

  const typeOptions = useMemo(
    () =>
      Object.entries(archives.types || {}).map(([value, label]) => ({ value, label })),
    [archives.types]
  );

  const tagOptions = useMemo(
    () => (notes.tags || []).map((tag) => ({ value: tag, label: tag })),
    [notes.tags]
  );

  const openCreate = (link = null) => {
    setEditing(null);
    setEditorArchive(link);
    form.resetFields();
    if (link) {
      form.setFieldsValue({
        trade_date: link.trade_date ? dayjs(link.trade_date) : null,
        symbol: link.symbol || undefined,
      });
    }
    setEditorOpen(true);
  };

  const openEdit = (note) => {
    setEditing(note);
    setEditorArchive(null);
    form.setFieldsValue({
      title: note.title,
      body: note.body,
      tags: note.tags || [],
      symbol: note.symbol || undefined,
      trade_date: note.trade_date ? dayjs(note.trade_date) : null,
    });
    setEditorOpen(true);
  };

  const loadDetail = async (archiveId) => {
    try {
      setDetail(await researchArchive(archiveId));
    } catch (error) {
      message.error(errorText(error));
    }
  };

  const submitNote = async () => {
    let values;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    const payload = {
      title: values.title?.trim(),
      body: values.body || "",
      tags: values.tags || [],
      symbol: values.symbol?.trim() || undefined,
      trade_date: values.trade_date ? values.trade_date.format("YYYY-MM-DD") : undefined,
      archive_id: editorArchive?.archive_id,
    };
    setSaving(true);
    try {
      if (editing) {
        await researchNoteUpdate(editing.note_id, payload);
        message.success("笔记已更新");
      } else {
        await researchNoteCreate(payload);
        message.success("笔记已保存");
      }
      setEditorOpen(false);
      setNotePreview(null);
      await loadNotes();
      if (detail) {
        await loadDetail(detail.archive_id);
      }
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setSaving(false);
    }
  };

  const removeNote = async (note) => {
    try {
      await researchNoteDelete(note.note_id);
      message.success("笔记已删除");
      setNotePreview(null);
      await loadNotes();
    } catch (error) {
      message.error(errorText(error));
    }
  };

  const runArchiveDecision = async () => {
    if (!archiveDay) return;
    setArchiving(true);
    try {
      const result = await archiveDecision(archiveDay.format("YYYY-MM-DD"));
      message.success(result.created ? "决策报告已归档" : "该内容已在档案中");
      await loadArchives();
      if (detail && detail.archive_type === "decision") {
        await loadDetail(result.item.archive_id);
      }
    } catch (error) {
      message.error(errorText(error));
    } finally {
      setArchiving(false);
    }
  };

  const noteColumns = [
    {
      title: "标题",
      dataIndex: "title",
      render: (value, record) => (
        <Button type="link" style={{ padding: 0 }} onClick={() => setNotePreview(record)}>
          {value}
        </Button>
      ),
    },
    {
      title: "标签",
      dataIndex: "tags",
      width: 220,
      render: (tags) => (
        <Space size={[4, 4]} wrap>
          {(tags || []).map((tag) => (
            <Tag key={tag}>{tag}</Tag>
          ))}
        </Space>
      ),
    },
    {
      title: "标的 / 关联",
      width: 200,
      render: (_, record) => (
        <Space size={4} wrap>
          {record.symbol ? <StockLink symbol={record.symbol} name={record.stock_name} /> : null}
          {record.archive_id ? <Tag color="blue">档案 #{record.archive_id}</Tag> : null}
          {!record.symbol && !record.archive_id ? <Text type="secondary">-</Text> : null}
        </Space>
      ),
    },
    {
      title: "更新时间",
      dataIndex: "updated_at",
      width: 130,
      render: (value) => <Text type="secondary">{formatStamp(value)}</Text>,
    },
    {
      title: "操作",
      width: 140,
      render: (_, record) => (
        <Space size={0}>
          <Button size="small" type="text" icon={<EditOutlined />} onClick={() => openEdit(record)}>
            编辑
          </Button>
          <Popconfirm title="删除这条笔记？" onConfirm={() => removeNote(record)}>
            <Button size="small" type="text" danger icon={<DeleteOutlined />} />
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const archiveColumns = [
    {
      title: "归档时间",
      dataIndex: "archived_at",
      width: 130,
      render: (value) => <Text type="secondary">{formatStamp(value)}</Text>,
    },
    {
      title: "类型",
      dataIndex: "archive_type",
      width: 110,
      render: (value, record) => <Tag color={statusColor(value)}>{record.type_label}</Tag>,
    },
    { title: "交易日", dataIndex: "trade_date", width: 110, render: (value) => value || "-" },
    {
      title: "标题",
      dataIndex: "title",
      render: (value, record) => (
        <Space direction="vertical" size={0}>
          <Button type="link" style={{ padding: 0 }} onClick={() => loadDetail(record.archive_id)}>
            {value}
          </Button>
          <Text type="secondary" ellipsis={{ tooltip: record.summary }} style={{ maxWidth: 480 }}>
            {record.summary}
          </Text>
        </Space>
      ),
    },
    {
      title: "标的 / 策略",
      width: 170,
      render: (_, record) => (
        <Space size={4} wrap>
          {record.symbol ? <StockLink symbol={record.symbol} /> : null}
          {record.strategy_id ? <Tag>策略 {record.strategy_id}</Tag> : null}
          {!record.symbol && !record.strategy_id ? <Text type="secondary">-</Text> : null}
        </Space>
      ),
    },
  ];

  const decisionCards = detail?.archive_type === "decision" ? detail.payload?.cards || [] : [];

  return (
    <div className="page-stack">
      <Card>
        <Tabs
          activeKey={tab}
          onChange={setTab}
          items={[
            {
              key: "notes",
              label: `研究笔记${notes.count ? `（${notes.count}）` : ""}`,
              children: (
                <Space direction="vertical" size={12} style={{ width: "100%" }}>
                  <Space wrap>
                    <Input.Search
                      allowClear
                      placeholder="搜索标题 / 正文"
                      style={{ width: 260 }}
                      onSearch={(value) => setNoteQuery((prev) => ({ ...prev, q: value.trim() }))}
                    />
                    <Select
                      allowClear
                      placeholder="按标签过滤"
                      style={{ width: 180 }}
                      options={tagOptions}
                      value={noteQuery.tag}
                      onChange={(value) => setNoteQuery((prev) => ({ ...prev, tag: value }))}
                    />
                    <Button icon={<ReloadOutlined />} onClick={loadNotes}>
                      刷新
                    </Button>
                    <Button type="primary" icon={<PlusOutlined />} onClick={() => openCreate()}>
                      新建笔记
                    </Button>
                  </Space>
                  <Table
                    rowKey="note_id"
                    size="small"
                    loading={notesLoading}
                    dataSource={notes.items}
                    columns={noteColumns}
                    pagination={false}
                    expandable={{
                      expandedRowRender: (record) => (
                        <Typography.Paragraph
                          style={{ marginBottom: 0, whiteSpace: "pre-wrap" }}
                        >
                          {record.body || "（空笔记）"}
                        </Typography.Paragraph>
                      ),
                    }}
                    locale={{
                      emptyText: (
                        <Empty
                          image={Empty.PRESENTED_IMAGE_SIMPLE}
                          description="还没有研究笔记，先记下今天的观察"
                        />
                      ),
                    }}
                  />
                </Space>
              ),
            },
            {
              key: "archives",
              label: `研究档案${archives.count ? `（${archives.count}）` : ""}`,
              children: (
                <Space direction="vertical" size={12} style={{ width: "100%" }}>
                  <Space wrap>
                    <Input.Search
                      allowClear
                      placeholder="搜索标题 / 摘要"
                      style={{ width: 260 }}
                      onSearch={(value) =>
                        setArchiveQuery((prev) => ({ ...prev, q: value.trim() }))
                      }
                    />
                    <Select
                      allowClear
                      placeholder="档案类型"
                      style={{ width: 160 }}
                      options={typeOptions}
                      value={archiveQuery.type}
                      onChange={(value) => setArchiveQuery((prev) => ({ ...prev, type: value }))}
                    />
                    <Button icon={<ReloadOutlined />} onClick={loadArchives}>
                      刷新
                    </Button>
                    <DatePicker
                      allowClear={false}
                      value={archiveDay}
                      onChange={(value) => value && setArchiveDay(value)}
                    />
                    <Button
                      icon={<FileTextOutlined />}
                      loading={archiving}
                      disabled={!archiveDay}
                      onClick={runArchiveDecision}
                    >
                      补归档决策
                    </Button>
                  </Space>
                  <Table
                    rowKey="archive_id"
                    size="small"
                    loading={archivesLoading}
                    dataSource={archives.items}
                    columns={archiveColumns}
                    pagination={false}
                    locale={{
                      emptyText: (
                        <Empty
                          image={Empty.PRESENTED_IMAGE_SIMPLE}
                          description="暂无档案；日终生成决策报告后会自动归档"
                        />
                      ),
                    }}
                  />
                </Space>
              ),
            },
          ]}
        />
      </Card>

      <Modal
        title={editing ? "编辑笔记" : "新建笔记"}
        open={editorOpen}
        onCancel={() => setEditorOpen(false)}
        onOk={submitNote}
        confirmLoading={saving}
        okText={editing ? "保存修改" : "保存"}
        width={720}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" preserve={false}>
          <Form.Item
            name="title"
            label="标题"
            rules={[{ required: true, message: "请填写标题" }]}
          >
            <Input maxLength={200} placeholder="例如：龙头高位分歧的次日应对" />
          </Form.Item>
          <Space size={12} style={{ display: "flex" }}>
            <Form.Item name="tags" label="标签" style={{ flex: 1 }}>
              <Select mode="tags" placeholder="输入后回车添加标签" tokenSeparators={[",", "，"]} />
            </Form.Item>
            <Form.Item name="symbol" label="关联个股" style={{ width: 200 }}>
              <Input placeholder="如 000001.SZ" maxLength={16} />
            </Form.Item>
            <Form.Item name="trade_date" label="关联交易日" style={{ width: 180 }}>
              <DatePicker style={{ width: "100%" }} />
            </Form.Item>
          </Space>
          {editorArchive ? (
            <Text type="secondary" style={{ display: "block", marginBottom: 12 }}>
              将关联档案：{editorArchive.title}
            </Text>
          ) : null}
          <Form.Item name="body" label="正文">
            <Input.TextArea rows={10} placeholder="记录结论、验证口径与后续观察点" />
          </Form.Item>
        </Form>
      </Modal>

      <Drawer
        title={notePreview?.title}
        open={Boolean(notePreview)}
        onClose={() => setNotePreview(null)}
        width={560}
        extra={
          notePreview ? (
            <Button icon={<EditOutlined />} onClick={() => openEdit(notePreview)}>
              编辑
            </Button>
          ) : null
        }
      >
        {notePreview ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Space size={4} wrap>
              {(notePreview.tags || []).map((tag) => (
                <Tag key={tag}>{tag}</Tag>
              ))}
              {notePreview.symbol ? (
                <StockLink symbol={notePreview.symbol} name={notePreview.stock_name} />
              ) : null}
            </Space>
            <Text type="secondary">
              更新于 {formatStamp(notePreview.updated_at)}
              {notePreview.trade_date ? ` · 交易日 ${notePreview.trade_date}` : ""}
            </Text>
            <Typography.Paragraph style={{ whiteSpace: "pre-wrap" }}>
              {notePreview.body || "（空笔记）"}
            </Typography.Paragraph>
          </Space>
        ) : null}
      </Drawer>

      <Drawer
        title={detail?.title}
        open={Boolean(detail)}
        onClose={() => setDetail(null)}
        width={760}
      >
        {detail ? (
          <Space direction="vertical" size={14} style={{ width: "100%" }}>
            <Descriptions
              size="small"
              column={2}
              items={[
                { key: "type", label: "类型", children: <Tag color={statusColor(detail.archive_type)}>{detail.type_label}</Tag> },
                { key: "date", label: "交易日", children: detail.trade_date || "-" },
                { key: "time", label: "归档时间", children: formatStamp(detail.archived_at) },
                { key: "hash", label: "内容哈希", children: <Text code>{String(detail.content_hash).slice(0, 12)}</Text> },
                { key: "strategies", label: "策略", children: detail.strategy_id ? `#${detail.strategy_id}` : "-" },
                {
                  key: "symbol",
                  label: "标的",
                  children: detail.symbol ? <StockLink symbol={detail.symbol} /> : "-",
                },
              ]}
            />
            <Text type="secondary">{detail.summary}</Text>

            {decisionCards.length ? (
              <>
                <Title level={5} style={{ margin: 0 }}>
                  个股卡（{decisionCards.length}）
                </Title>
                <Table
                  rowKey={(record) => `${record.strategy_id}-${record.symbol}`}
                  size="small"
                  pagination={false}
                  dataSource={decisionCards}
                  columns={[
                    {
                      title: "个股",
                      dataIndex: "symbol",
                      render: (value, record) => <StockLink symbol={value} name={record.name} />,
                    },
                    {
                      title: "策略",
                      dataIndex: "strategy_name",
                      width: 130,
                      render: (value) => value || "-",
                    },
                    {
                      title: "结论",
                      dataIndex: "conclusion",
                      width: 90,
                      render: (value) => (
                        <Tag color={CONCLUSION_COLORS[value] || "default"}>{value || "-"}</Tag>
                      ),
                    },
                    {
                      title: "收盘",
                      dataIndex: "close",
                      width: 100,
                      render: (value) => (value == null ? "-" : value),
                    },
                  ]}
                />
              </>
            ) : null}

            <Divider style={{ margin: "4px 0" }}>关联笔记</Divider>
            <Space>
              <Button
                size="small"
                icon={<PlusOutlined />}
                onClick={() =>
                  openCreate({
                    archive_id: detail.archive_id,
                    title: detail.title,
                    trade_date: detail.trade_date,
                    symbol: detail.symbol,
                  })
                }
              >
                为这份档案记一笔
              </Button>
            </Space>
            {detail.notes?.length ? (
              <List
                size="small"
                dataSource={detail.notes}
                renderItem={(note) => (
                  <List.Item
                    actions={[
                      <Button
                        key="open"
                        size="small"
                        type="link"
                        onClick={() => {
                          const full = notes.items.find((item) => item.note_id === note.note_id);
                          if (full) {
                            setNotePreview(full);
                          } else {
                            setNoteQuery({ q: "", tag: undefined });
                            setTab("notes");
                          }
                        }}
                      >
                        查看
                      </Button>,
                    ]}
                  >
                    <Space>
                      <Text>{note.title}</Text>
                      {(note.tags || []).map((tag) => (
                        <Tag key={tag}>{tag}</Tag>
                      ))}
                    </Space>
                  </List.Item>
                )}
              />
            ) : (
              <Text type="secondary">还没有关联笔记</Text>
            )}

            <Collapse
              items={[
                {
                  key: "payload",
                  label: "原始 payload",
                  children: (
                    <pre style={{ maxHeight: 360, overflow: "auto", fontSize: 12 }}>
                      {JSON.stringify(detail.payload, null, 2)}
                    </pre>
                  ),
                },
              ]}
            />
          </Space>
        ) : (
          <Spin />
        )}
      </Drawer>
    </div>
  );
}
