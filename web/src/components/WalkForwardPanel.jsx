import { useEffect, useMemo, useState } from "react";
import { Button, Card, Empty, Modal, Space, Table, Tag, Typography, message } from "antd";
import { errorText, walkForwardRun, walkForwardRuns, walkForwardStart } from "../api.js";

const VERDICT_META = {
  pass: { color: "success", label: "通过" },
  warn: { color: "warning", label: "观察" },
  fail: { color: "error", label: "失效" },
};

const STATUS_META = {
  running: { color: "processing", label: "进行中" },
  done: null,
  failed: { color: "error", label: "执行失败" },
  cancelled: { color: "default", label: "已取消" },
};

export function pct(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  return `${(Number(value) * 100).toFixed(1)}%`;
}

export function verdictTag(run) {
  if (!run) {
    return <Tag>未复验</Tag>;
  }
  if (run.status !== "done") {
    const meta = STATUS_META[run.status] || { color: "default", label: run.status };
    return <Tag color={meta.color}>{meta.label}</Tag>;
  }
  const verdict = run.summary?.verdict;
  const meta = VERDICT_META[verdict] || { color: "default", label: verdict || "未知" };
  return <Tag color={meta.color}>{meta.label}</Tag>;
}

function FoldTable({ folds }) {
  return (
    <Table
      size="small"
      rowKey="index"
      dataSource={folds}
      pagination={false}
      scroll={{ x: 860 }}
      columns={[
        { title: "折叠", dataIndex: "index", width: 70 },
        {
          title: "训练区间",
          dataIndex: "train_range",
          width: 210,
          render: (range) => (range ? `${range[0]} ~ ${range[1]}` : "-"),
        },
        {
          title: "检验区间",
          dataIndex: "test_range",
          width: 210,
          render: (range) => (range ? `${range[0]} ~ ${range[1]}` : "-"),
        },
        {
          title: "训练收益",
          key: "train_return",
          width: 100,
          render: (_, row) => pct(row.train?.total_return),
        },
        {
          title: "训练夏普",
          key: "train_sharpe",
          width: 100,
          render: (_, row) => row.train?.sharpe?.toFixed?.(2) ?? "-",
        },
        {
          title: "样本外收益",
          key: "test_return",
          width: 110,
          render: (_, row) => pct(row.test?.total_return),
        },
        {
          title: "样本外夏普",
          key: "test_sharpe",
          width: 110,
          render: (_, row) => row.test?.sharpe?.toFixed?.(2) ?? "-",
        },
        {
          title: "样本外成交",
          key: "test_fills",
          width: 100,
          render: (_, row) => row.test?.fills ?? 0,
        },
      ]}
    />
  );
}

export default function WalkForwardPanel({ strategies = [] }) {
  const [runs, setRuns] = useState([]);
  const [loading, setLoading] = useState(false);
  const [runningId, setRunningId] = useState(null);
  const [detail, setDetail] = useState(null);
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailLoading, setDetailLoading] = useState(false);

  const loadRuns = async () => {
    setLoading(true);
    try {
      const rows = await walkForwardRuns({ limit: 200 });
      setRuns(rows);
      return rows;
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadRuns().catch((error) => message.error(`复验记录加载失败：${errorText(error)}`));
  }, []);

  const latestByStrategy = useMemo(() => {
    const map = new Map();
    for (const run of runs) {
      if (!map.has(run.strategy_id)) {
        map.set(run.strategy_id, run);
      }
    }
    return map;
  }, [runs]);

  const rows = useMemo(
    () => strategies.map((strategy) => ({ ...strategy, run: latestByStrategy.get(strategy.strategy_id) })),
    [strategies, latestByStrategy]
  );

  const handleRefresh = async () => {
    try {
      await loadRuns();
    } catch (error) {
      message.error(`刷新失败：${errorText(error)}`);
    }
  };

  const handleStart = async (row) => {
    setRunningId(row.strategy_id);
    try {
      await walkForwardStart(row.strategy_id);
      message.success(`已提交 ${row.name} 复验任务，完成后点「刷新」查看`);
    } catch (error) {
      message.error(`提交失败：${errorText(error)}`);
    } finally {
      setRunningId(null);
    }
  };

  const openDetail = async (run) => {
    setDetailOpen(true);
    setDetailLoading(true);
    try {
      setDetail(await walkForwardRun(run.wf_id));
    } catch (error) {
      message.error(`复验详情加载失败：${errorText(error)}`);
      setDetailOpen(false);
    } finally {
      setDetailLoading(false);
    }
  };

  const summary = detail?.summary || {};
  const reasons = summary.reasons || [];

  return (
    <Card
      title="Walk-forward 复验"
      extra={
        <Space>
          <Typography.Text type="secondary">
            固定当前配置滚动训练/样本外，样本外失效提示退役或重调
          </Typography.Text>
          <Button onClick={handleRefresh} loading={loading}>刷新</Button>
        </Space>
      }
    >
      <Table
        rowKey="strategy_id"
        loading={loading}
        dataSource={rows}
        locale={{ emptyText: <Empty description="暂无策略配置" /> }}
        pagination={{ defaultPageSize: 10, showTotal: (total) => `共 ${total} 条` }}
        scroll={{ x: 900 }}
        columns={[
          {
            title: "策略",
            key: "name",
            width: 200,
            render: (_, row) => (
              <Space direction="vertical" size={0}>
                <Typography.Text strong>{row.name}</Typography.Text>
                <Typography.Text type="secondary">v{row.version} · {row.status}</Typography.Text>
              </Space>
            ),
          },
          {
            title: "最新判定",
            key: "verdict",
            width: 100,
            render: (_, row) => verdictTag(row.run),
          },
          {
            title: "复验日",
            key: "anchor",
            width: 110,
            render: (_, row) => row.run?.summary?.anchor || "-",
          },
          {
            title: "样本外收益",
            key: "oos_return",
            width: 110,
            render: (_, row) => pct(row.run?.summary?.oos_return),
          },
          {
            title: "样本外夏普",
            key: "oos_sharpe",
            width: 110,
            render: (_, row) =>
              row.run?.summary?.oos_sharpe === undefined || row.run?.summary?.oos_sharpe === null
                ? "-"
                : Number(row.run.summary.oos_sharpe).toFixed(2),
          },
          {
            title: "盈利季度",
            key: "positive",
            width: 110,
            render: (_, row) => {
              const item = row.run?.summary;
              if (!item || !item.folds) {
                return "-";
              }
              return `${item.positive_folds ?? 0}/${item.folds}`;
            },
          },
          {
            title: "操作",
            key: "actions",
            width: 150,
            render: (_, row) => (
              <Space size={0} wrap>
                <Button
                  type="link"
                  size="small"
                  loading={runningId === row.strategy_id}
                  onClick={() => handleStart(row)}
                >
                  立即复验
                </Button>
                <Button
                  type="link"
                  size="small"
                  disabled={!row.run}
                  onClick={() => openDetail(row.run)}
                >
                  详情
                </Button>
              </Space>
            ),
          },
        ]}
      />

      <Modal
        title={detail ? `复验详情 · ${detail.strategy_name} #${detail.wf_id}` : "复验详情"}
        open={detailOpen}
        onCancel={() => setDetailOpen(false)}
        footer={null}
        width={1100}
        loading={detailLoading}
      >
        {detail ? (
          <div className="page-stack">
            <Space wrap>
              {verdictTag(detail)}
              <Typography.Text type="secondary">
                窗口 {summary.window?.start} ~ {summary.window?.end} · 训练 {summary.train_months}
                个月 / 样本外 {summary.test_months} 个月 × {summary.folds} 折
              </Typography.Text>
              <Typography.Text type="secondary">
                样本外收益 {pct(summary.oos_return)} · 夏普{" "}
                {summary.oos_sharpe === null || summary.oos_sharpe === undefined
                  ? "-"
                  : Number(summary.oos_sharpe).toFixed(2)}{" "}
                · 衰减{" "}
                {summary.sharpe_decay === null || summary.sharpe_decay === undefined
                  ? "-"
                  : Number(summary.sharpe_decay).toFixed(2)}
              </Typography.Text>
            </Space>
            {reasons.length ? (
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {reasons.map((reason, index) => (
                  <li key={`${reason}-${index}`}>{reason}</li>
                ))}
              </ul>
            ) : null}
            <FoldTable folds={detail.folds || []} />
          </div>
        ) : null}
      </Modal>
    </Card>
  );
}
