import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  Drawer,
  Empty,
  List,
  Modal,
  Popconfirm,
  Progress,
  Select,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { CloseCircleOutlined, DeleteOutlined, ReloadOutlined } from "@ant-design/icons";
import dayjs from "dayjs";
import { api, errorText } from "../api.js";
import {
  STEP_STATUS,
  channelLabel,
  describeStep,
  formatDuration,
  stepDuration,
  stepLabel,
  unitLabel,
} from "../pipelineLabels.js";

const ACTIVE = new Set(["queued", "paused", "running", "cancelling"]);
const TERMINAL = new Set(["succeeded", "failed", "cancelled", "abandoned"]);
const STATUS = {
  queued: ["default", "排队中"],
  paused: ["warning", "已暂停"],
  running: ["processing", "运行中"],
  succeeded: ["success", "成功"],
  failed: ["error", "失败"],
  cancelling: ["warning", "取消中"],
  cancelled: ["default", "已取消"],
  abandoned: ["warning", "僵尸"],
};
const TEMPLATES = [
  { value: "daily_ingest", label: "日线数据拉取" },
  { value: "replay_ingest", label: "复盘数据准备" },
  { value: "strategy_backtest", label: "策略回测" },
  { value: "daily_pipeline", label: "日终主链路" },
  { value: "board_refresh", label: "板块归属刷新" },
  { value: "index_refresh", label: "大盘指数刷新" },
  { value: "anchor_check", label: "沪深300等权锚点" },
  { value: "social_ingest", label: "社区舆情采集" },
  { value: "social_watch", label: "博主发言监听" },
];
const WORK_ITEM_STATUS = {
  queued: ["default", "queued"],
  running: ["processing", "running"],
  succeeded: ["success", "succeeded"],
  failed: ["error", "failed"],
  skipped: ["default", "skipped"],
};

function statusTag(status, dependencyWaiting = false) {
  if (status === "queued" && dependencyWaiting) return <Tag color="warning">等待前置</Tag>;
  const [color, label] = STATUS[status] || ["default", status];
  return <Tag color={color}>{label}</Tag>;
}

function workItemStatusTag(status) {
  const [color, label] = WORK_ITEM_STATUS[status] || ["default", status];
  return <Tag color={color}>{label}</Tag>;
}

function taskProgress(task) {
  const total = task.progress_total;
  const percent = total > 0 ? Math.min(100, Math.round((task.progress_current / total) * 100)) : 0;
  return (
    <Space size={8}>
      <Progress
        percent={percent}
        size="small"
        style={{ width: 110, margin: 0 }}
        status={task.status === "failed" ? "exception" : task.status === "succeeded" ? "success" : "active"}
        format={() => (total > 0 ? `${task.progress_current}/${total}` : "-")}
      />
    </Space>
  );
}

function formatTime(value) {
  return value ? dayjs(value).format("MM-DD HH:mm:ss") : "-";
}

function templateLabel(kind) {
  return TEMPLATES.find((item) => item.value === kind)?.label || kind;
}

function occurrenceLabel(value) {
  if (!value) return "-";
  if (value === "initial") return "创建时执行";
  if (value === "once") return "单次计划";
  if (value.startsWith("daily:")) return `每日日次 ${value.slice(6)}`;
  if (value.startsWith("weekly:")) return `每周日次 ${value.slice(7)}`;
  if (value.startsWith("monthly:")) return `每月日次 ${value.slice(8)}`;
  if (value.startsWith("manual:")) return "手工执行";
  return value;
}

export default function TasksPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [tasks, setTasks] = useState([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState(null);
  const [kind, setKind] = useState();
  const [status, setStatus] = useState();
  const [selectedId, setSelectedId] = useState(null);
  const [selectedTask, setSelectedTask] = useState(null);
  const [logs, setLogs] = useState([]);
  const [workItems, setWorkItems] = useState([]);
  const [pipelineRun, setPipelineRun] = useState(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [pendingAction, setPendingAction] = useState(null);
  const actionPending = useRef(false);

  const loadTasks = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const rows = await api.get("/api/tasks", { kind, status, limit: 100 });
      setTasks(rows || []);
      setLoadError(null);
    } catch (error) {
      setLoadError(errorText(error));
    } finally {
      if (!silent) setLoading(false);
    }
  }, [kind, status]);

  const loadTask = useCallback(async (taskId) => {
    if (!taskId) return;
    try {
      const task = await api.get(`/api/tasks/${taskId}`);
      setSelectedTask(task);
    } catch {
      // 列表仍可提供摘要；详情接口失败时保留当前内容。
    }
  }, []);

  const loadLogs = useCallback(async (taskId) => {
    if (!taskId) return;
    try {
      const rows = await api.get(`/api/tasks/${taskId}/logs`, { limit: 500 });
      setLogs(rows || []);
    } catch {
      setLogs([]);
    }
  }, []);

  const loadWorkItems = useCallback(async (taskId) => {
    if (!taskId) return;
    try {
      const rows = await api.get(`/api/tasks/${taskId}/work-items`);
      setWorkItems(rows || []);
    } catch {
      setWorkItems([]);
    }
  }, []);

  const loadPipelineRun = useCallback(async (runId) => {
    if (!runId) {
      setPipelineRun(null);
      return;
    }
    try {
      setPipelineRun(await api.get(`/api/pipeline/runs/${runId}`));
    } catch {
      setPipelineRun(null);
    }
  }, []);

  useEffect(() => {
    loadTasks();
    const timer = setInterval(() => loadTasks(true), 3000);
    return () => clearInterval(timer);
  }, [loadTasks]);

  useEffect(() => {
    const value = Number(searchParams.get("task"));
    if (Number.isInteger(value) && value > 0) {
      setSelectedId(value);
      setDrawerOpen(true);
    }
  }, [searchParams]);

  const selected = useMemo(
    () => selectedTask?.task_id === selectedId
      ? selectedTask
      : tasks.find((item) => item.task_id === selectedId) || null,
    [selectedId, selectedTask, tasks]
  );

  const retryChain = useMemo(() => {
    if (!selected) return [];
    const byId = new Map(tasks.map((task) => [task.task_id, task]));
    byId.set(selected.task_id, selected);
    let root = selected;
    const visited = new Set([root.task_id]);
    while (root.parent_task_id && byId.has(root.parent_task_id) && !visited.has(root.parent_task_id)) {
      root = byId.get(root.parent_task_id);
      visited.add(root.task_id);
    }
    const rootId = selected.retry_root_task_id || root.task_id;
    return [...byId.values()]
      .filter((task) => task.task_id === rootId || task.retry_root_task_id === rootId)
      .sort((left, right) => (left.retry_attempt || 0) - (right.retry_attempt || 0) || left.task_id - right.task_id);
  }, [selected, tasks]);

  const pipelineRunId = useMemo(() => {
    if (!selected || selected.kind !== "daily_pipeline") return null;
    const raw = selected.result?.run_id
      ?? (selected.source_type === "pipeline_run" ? selected.source_id : null);
    const value = Number(raw);
    return Number.isInteger(value) && value > 0 ? value : null;
  }, [selected]);

  useEffect(() => {
    if (!selectedId || !drawerOpen) return undefined;
    setLogs([]);
    setWorkItems([]);
    setPipelineRun(null);
    loadTask(selectedId);
    loadLogs(selectedId);
    loadWorkItems(selectedId);
    loadPipelineRun(pipelineRunId);
    if (!ACTIVE.has(selected?.status)) return undefined;
    const timer = setInterval(() => {
      loadTask(selectedId);
      loadLogs(selectedId);
      loadWorkItems(selectedId);
      loadPipelineRun(pipelineRunId);
    }, 3000);
    return () => clearInterval(timer);
    // selected.status 仅用于在开始与终态之间切换轮询。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId, drawerOpen, selected?.status, pipelineRunId, loadTask, loadLogs, loadWorkItems, loadPipelineRun]);

  const openTask = (task) => {
    setSelectedId(task.task_id);
    setSelectedTask(task);
    setDrawerOpen(true);
    setSearchParams({ task: String(task.task_id) });
  };

  const closeDrawer = () => {
    setDrawerOpen(false);
    setSearchParams({}, { replace: true });
  };

  const action = async (task, verb) => {
    if (actionPending.current) return;
    actionPending.current = true;
    setPendingAction(`${task.task_id}:${verb}`);
    try {
      if (verb === "delete") {
        await api.del(`/api/tasks/${task.task_id}`);
        message.success("任务已删除");
        closeDrawer();
        setSelectedId(null);
        setSelectedTask(null);
        setLogs([]);
        setWorkItems([]);
        await loadTasks();
        return;
      }
      const payload = await api.post(`/api/tasks/${task.task_id}/${verb}`);
      if (verb === "retry") {
        message.success(`已创建重新执行任务 #${payload.task_id}`);
        openTask(payload);
      } else {
        message.success("操作已提交");
      }
      const targetId = verb === "retry" ? payload.task_id : task.task_id;
      await Promise.all([
        loadTasks(),
        loadTask(targetId),
        loadLogs(targetId),
        loadWorkItems(targetId),
      ]);
    } catch (error) {
      message.error(`操作失败：${errorText(error)}`);
    } finally {
      actionPending.current = false;
      setPendingAction(null);
    }
  };

  const abandon = (task) => {
    Modal.confirm({
      title: `将任务 #${task.task_id} 标记为僵尸？`,
      content: "仅统一任务状态会变为僵尸，不会强杀后台线程；线程迟到结果也不会覆盖该状态。",
      okText: "标记僵尸",
      okButtonProps: { danger: true },
      onOk: () => action(task, "abandon"),
    });
  };

  const taskActions = (task, drawer = false) => (
    <Space size={4} wrap onClick={(event) => event.stopPropagation()}>
      {task.status === "queued" ? (
        <Popconfirm
          title="确认暂停该任务？"
          okText="确认暂停"
          onConfirm={() => action(task, "pause")}
        >
          <Button size="small" disabled={pendingAction !== null}>暂停</Button>
        </Popconfirm>
      ) : null}
      {task.status === "paused" ? (
        <Popconfirm
          title="确认继续执行该任务？"
          okText="确认继续"
          onConfirm={() => action(task, "resume")}
        >
          <Button size="small" disabled={pendingAction !== null}>继续</Button>
        </Popconfirm>
      ) : null}
      {["queued", "paused", "running"].includes(task.status) ? (
        <Popconfirm
          title="确认终止该任务？"
          description="将在安全检查点停止，阻塞中的外部调用可能暂不响应"
          okText="确认终止"
          okButtonProps={{ danger: true }}
          onConfirm={() => action(task, "cancel")}
        >
          <Button size="small" danger disabled={pendingAction !== null} icon={<CloseCircleOutlined />}>终止</Button>
        </Popconfirm>
      ) : null}
      {TERMINAL.has(task.status) ? (
        <Button
          size="small"
          type={drawer ? "primary" : "default"}
          disabled={pendingAction !== null}
          icon={<ReloadOutlined />}
          onClick={() => action(task, "retry")}
        >
          重新执行
        </Button>
      ) : null}
      {["running", "cancelling"].includes(task.status) ? (
        <Button size="small" danger disabled={pendingAction !== null} icon={<DeleteOutlined />} onClick={() => abandon(task)}>僵尸</Button>
      ) : null}
      {task.status === "queued" || task.status === "paused" || TERMINAL.has(task.status) ? (
        <Popconfirm
          title={`确认删除任务 #${task.task_id}？`}
          description="将永久删除该任务的日志和工作项，且不可恢复。"
          okText="确认删除"
          okButtonProps={{ danger: true }}
          onConfirm={() => action(task, "delete")}
        >
          <Button size="small" danger disabled={pendingAction !== null} icon={<DeleteOutlined />}>删除</Button>
        </Popconfirm>
      ) : null}
    </Space>
  );

  const columns = [
    {
      title: "任务",
      dataIndex: "name",
      render: (name, task) => (
        <Space direction="vertical" size={0}>
          <Typography.Link onClick={() => openTask(task)}>#{task.task_id} {name}</Typography.Link>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {templateLabel(task.kind)}
            {task.retry_root_task_id ? ` · 重试链 #${task.retry_root_task_id}` : ""}
            {task.parent_task_id ? ` · 重试自 #${task.parent_task_id}` : ""}
            {task.definition_id ? ` · 配置 #${task.definition_id} · ${occurrenceLabel(task.occurrence_key)}` : ""}
          </Typography.Text>
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "status",
      width: 95,
      render: (value, task) => statusTag(value, task.dependency_waiting),
    },
    { title: "进度", key: "progress", width: 165, render: (_, task) => taskProgress(task) },
    {
      title: "自动重试",
      key: "retry",
      width: 190,
      render: (_, task) => (
        <Space direction="vertical" size={0}>
          <Typography.Text>尝试 {task.retry_attempt || 0} / 上限 {task.auto_retry_limit || 0}</Typography.Text>
          <Typography.Text type={task.next_retry_at ? "warning" : "secondary"} style={{ fontSize: 12 }}>
            {task.next_retry_at
              ? `下次 ${formatTime(task.next_retry_at)}`
              : `间隔 ${task.auto_retry_interval_seconds ?? 300} 秒`}
          </Typography.Text>
        </Space>
      ),
    },
    { title: "计划执行", dataIndex: "run_at", width: 135, render: formatTime },
    { title: "创建时间", dataIndex: "created_at", width: 135, render: formatTime },
    { title: "结束时间", dataIndex: "finished_at", width: 135, render: formatTime },
    {
      title: "错误",
      dataIndex: "error",
      ellipsis: true,
      render: (value) => <Typography.Text type={value ? "danger" : "secondary"}>{value || "-"}</Typography.Text>,
    },
    { title: "操作", key: "actions", width: 190, render: (_, task) => taskActions(task) },
  ];

  const workItemColumns = [
    {
      title: "工作单元",
      dataIndex: "unit_key",
      ellipsis: true,
      render: (value) => <span title={value}>{unitLabel(value) || "-"}</span>,
    },
    {
      title: "渠道",
      dataIndex: "channel",
      width: 120,
      render: (value) => <span title={value}>{channelLabel(value)}</span>,
    },
    { title: "状态", dataIndex: "status", width: 105, render: workItemStatusTag },
    { title: "行数", dataIndex: "row_count", width: 75, render: (value) => value ?? "-" },
    {
      title: "错误",
      dataIndex: "error",
      ellipsis: true,
      render: (value) => <Typography.Text type={value ? "danger" : "secondary"}>{value || "-"}</Typography.Text>,
    },
    { title: "完成时间", dataIndex: "finished_at", width: 135, render: formatTime },
  ];

  return (
    <div className="page-stack">
      {loadError ? <Alert type="error" showIcon message="任务列表加载失败" description={loadError} /> : null}
      <Card
        title="任务执行中心"
        extra={(
          <Space wrap>
            <Select allowClear placeholder="类型" style={{ width: 140 }} value={kind} onChange={setKind} options={TEMPLATES} />
            <Select allowClear placeholder="状态" style={{ width: 110 }} value={status} onChange={setStatus} options={Object.entries(STATUS).map(([value, item]) => ({ value, label: item[1] }))} />
            <Button icon={<ReloadOutlined />} onClick={() => loadTasks()}>刷新</Button>
          </Space>
        )}
      >
        <Table
          rowKey="task_id"
          loading={loading}
          dataSource={tasks}
          columns={columns}
          scroll={{ x: 1440 }}
          pagination={{ defaultPageSize: 20, hideOnSinglePage: true }}
          locale={{ emptyText: <Empty description="暂无任务" /> }}
          onRow={(task) => ({ onClick: () => openTask(task), style: { cursor: "pointer" } })}
        />
      </Card>

      <Drawer title={selected ? `任务 #${selected.task_id} · ${selected.name}` : "任务详情"} width={860} open={drawerOpen} onClose={closeDrawer}>
        {selected ? (
          <Space direction="vertical" size={16} style={{ width: "100%" }}>
            <Descriptions bordered size="small" column={2}>
              <Descriptions.Item label="状态">{statusTag(selected.status, selected.dependency_waiting)}</Descriptions.Item>
              <Descriptions.Item label="类型">{templateLabel(selected.kind)}</Descriptions.Item>
              <Descriptions.Item label="计划执行">{formatTime(selected.run_at)}</Descriptions.Item>
              <Descriptions.Item label="创建">{formatTime(selected.created_at)}</Descriptions.Item>
              <Descriptions.Item label="开始">{formatTime(selected.started_at)}</Descriptions.Item>
              <Descriptions.Item label="结束">{formatTime(selected.finished_at)}</Descriptions.Item>
              {selected.definition_id ? <Descriptions.Item label="来源配置">#{selected.definition_id}</Descriptions.Item> : null}
              {selected.dependency_wait_reason ? (
                <Descriptions.Item label="前置依赖" span={2}>
                  <Typography.Text type="warning">{selected.dependency_wait_reason}</Typography.Text>
                </Descriptions.Item>
              ) : null}
              {selected.occurrence_key ? <Descriptions.Item label="执行日次">{occurrenceLabel(selected.occurrence_key)}</Descriptions.Item> : null}
              <Descriptions.Item label="重试尝试 / 上限">
                {selected.retry_attempt || 0} / {selected.auto_retry_limit || 0}
                <Typography.Text type="secondary">（间隔 {selected.auto_retry_interval_seconds ?? 300} 秒）</Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label="下次自动重试">
                <Typography.Text type={selected.next_retry_at ? "warning" : "secondary"}>
                  {selected.next_retry_at ? formatTime(selected.next_retry_at) : "无待执行重试"}
                </Typography.Text>
              </Descriptions.Item>
              {(selected.parent_task_id || selected.retry_root_task_id || retryChain.length > 1) ? (
                <Descriptions.Item label="重试链（执行顺序）" span={2}>
                  <Space size={6} wrap>
                    {retryChain.map((task, index) => (
                      <span key={task.task_id}>
                        {index > 0 ? <Typography.Text type="secondary">→ </Typography.Text> : null}
                        <Typography.Link onClick={() => openTask(task)}>
                          #{task.task_id} {task.retry_attempt > 0 ? `第 ${task.retry_attempt} 次重试` : task.parent_task_id ? "手工重试" : "初始执行"}
                        </Typography.Link>
                        {" "}{statusTag(task.status)}
                      </span>
                    ))}
                  </Space>
                </Descriptions.Item>
              ) : null}
              <Descriptions.Item label="参数" span={2}><code>{JSON.stringify(selected.params)}</code></Descriptions.Item>
              {selected.error ? <Descriptions.Item label="错误" span={2}><Typography.Text type="danger">{selected.error}</Typography.Text></Descriptions.Item> : null}
            </Descriptions>
            {taskProgress(selected)}
            {taskActions(selected, true)}
            {pipelineRun?.steps?.length ? (
              <Card size="small" title={`链路步骤（${pipelineRun.steps.length}）`}>
                <Table
                  size="small"
                  rowKey="name"
                  pagination={false}
                  dataSource={pipelineRun.steps}
                  columns={[
                    {
                      title: "步骤",
                      dataIndex: "name",
                      width: 200,
                      render: (value) => (
                        <Space direction="vertical" size={0}>
                          <Typography.Text strong>{stepLabel(value)}</Typography.Text>
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{value}</Typography.Text>
                        </Space>
                      ),
                    },
                    {
                      title: "状态",
                      dataIndex: "status",
                      width: 100,
                      render: (value) => {
                        const [color, text] = STEP_STATUS[value] || ["default", value || "-"];
                        return <Tag color={color}>{text}</Tag>;
                      },
                    },
                    {
                      title: "耗时",
                      width: 95,
                      render: (_, step) => formatDuration(stepDuration(step)),
                    },
                    {
                      title: "说明",
                      dataIndex: "detail",
                      render: (_, step) => (
                        step.error ? (
                          <Typography.Text type="danger" ellipsis={{ tooltip: step.error }}>
                            {step.error}
                          </Typography.Text>
                        ) : (
                          <Typography.Text type="secondary">{describeStep(step) || "-"}</Typography.Text>
                        )
                      ),
                    },
                  ]}
                />
              </Card>
            ) : null}
            {selected.result ? <pre className="json-preview">{JSON.stringify(selected.result, null, 2)}</pre> : null}
            <Card size="small" title={`工作项（${workItems.length}）`}>
              <Table
                size="small"
                rowKey="work_item_id"
                dataSource={workItems}
                columns={workItemColumns}
                scroll={{ x: 720 }}
                pagination={{ defaultPageSize: 10, hideOnSinglePage: true }}
                locale={{ emptyText: "暂无工作项" }}
              />
            </Card>
            <Card size="small" title={`执行日志（${logs.length}）`}>
              <List
                size="small"
                dataSource={logs}
                locale={{ emptyText: "暂无日志" }}
                renderItem={(log) => (
                  <List.Item>
                    <Space direction="vertical" size={2} style={{ width: "100%" }}>
                      <Space><Tag color={log.level === "error" ? "error" : log.level === "warning" ? "warning" : "default"}>{log.level}</Tag><Typography.Text>{log.message}</Typography.Text></Space>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>{formatTime(log.created_at)}{Object.keys(log.detail || {}).length ? ` · ${JSON.stringify(log.detail)}` : ""}</Typography.Text>
                    </Space>
                  </List.Item>
                )}
              />
            </Card>
          </Space>
        ) : <Empty description="未找到任务详情" />}
      </Drawer>
    </div>
  );
}
