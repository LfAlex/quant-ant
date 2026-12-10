import { useCallback, useEffect, useState } from "react";
import {
  Alert, Button, Card, Descriptions, Popconfirm, Space, Spin, Table, Tag, Typography, message,
} from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { adminApi, errorText } from "../../api.js";

function formatIdle(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "-";
  if (value < 60) return `${Math.round(value)} 秒`;
  if (value < 3600) return `${Math.floor(value / 60)} 分钟`;
  return `${(value / 3600).toFixed(1)} 小时`;
}

function formatTime(value) {
  if (!value) return "-";
  return String(value).replace("T", " ").slice(0, 19);
}

export default function AdminPipelineLockPage() {
  const [status, setStatus] = useState(null);
  const [loading, setLoading] = useState(true);
  const [releasing, setReleasing] = useState(false);
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setStatus(await adminApi.pipelineLock());
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const release = async () => {
    setReleasing(true);
    try {
      const result = await adminApi.releasePipelineLock();
      const terminated = result.terminated?.length || 0;
      const abandoned = result.abandoned_runs?.length || 0;
      if (terminated || abandoned) {
        message.success(`已终止 ${terminated} 个持锁会话，收口 ${abandoned} 条运行记录`);
      } else {
        message.info("当前没有需要释放的日终锁");
      }
      await load();
    } catch (err) {
      message.error(errorText(err));
      await load();
    } finally {
      setReleasing(false);
    }
  };

  const holder = status?.holder;
  const runningRuns = status?.running_runs || [];
  const canRelease = Boolean(status?.held) || runningRuns.length > 0;

  const runningColumns = [
    { title: "运行 ID", dataIndex: "run_id", width: 100 },
    { title: "交易日", dataIndex: "trade_date", width: 120 },
    { title: "模式", dataIndex: "mode", width: 100 },
    { title: "开始时间", dataIndex: "started_at", render: formatTime },
  ];

  return (
    <>
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
      <Card
        title="日终 advisory lock"
        extra={<Button icon={<ReloadOutlined />} onClick={load} loading={loading}>刷新</Button>}
      >
        {loading && !status ? (
          <Spin style={{ display: "block", padding: 32, textAlign: "center" }} />
        ) : (
          <Space direction="vertical" size="middle" style={{ width: "100%" }}>
            {status?.held ? (
              <Alert
                type={holder?.stale ? "warning" : "info"}
                showIcon
                message={holder?.stale ? "锁被僵尸会话占用" : "锁被活跃会话占用"}
                description={
                  holder?.stale
                    ? "持锁会话早于当前 API 进程启动，通常是上次进程异常退出遗留。可以安全释放。"
                    : "持锁会话属于当前 API 进程，可能仍在执行日终链路。请先在任务中心取消对应任务，勿强制释放。"
                }
              />
            ) : (
              <Alert type="success" showIcon message="当前没有日终运行持锁" />
            )}
            {holder ? (
              <Descriptions bordered size="small" column={2}>
                <Descriptions.Item label="持锁 pid">{holder.pid}</Descriptions.Item>
                <Descriptions.Item label="连接状态">
                  <Tag color={holder.state === "active" ? "blue" : "default"}>{holder.state}</Tag>
                  {holder.stale ? <Tag color="orange">僵尸会话</Tag> : null}
                </Descriptions.Item>
                <Descriptions.Item label="空闲时长">{formatIdle(holder.idle_seconds)}</Descriptions.Item>
                <Descriptions.Item label="应用名">{holder.application_name || "-"}</Descriptions.Item>
                <Descriptions.Item label="连接建立">{formatTime(holder.backend_start)}</Descriptions.Item>
                <Descriptions.Item label="最近查询">{formatTime(holder.query_start)}</Descriptions.Item>
              </Descriptions>
            ) : null}
            <Space>
              <Popconfirm
                title="释放日终锁"
                description="将终止上一代进程遗留的持锁会话，并把状态为 running 的运行记录标记为 failed。确认执行？"
                okText="释放"
                cancelText="取消"
                okButtonProps={{ danger: true }}
                onConfirm={release}
                disabled={!canRelease}
              >
                <Button danger disabled={!canRelease} loading={releasing}>
                  释放日终锁
                </Button>
              </Popconfirm>
              <Typography.Text type="secondary">
                只会终止早于当前 API 进程启动、且当前空闲的持锁会话。
              </Typography.Text>
            </Space>
          </Space>
        )}
      </Card>
      <Card title="状态为 running 的运行记录" style={{ marginTop: 16 }}>
        <Table
          rowKey="run_id"
          size="small"
          columns={runningColumns}
          dataSource={runningRuns}
          pagination={false}
          locale={{ emptyText: "没有运行中的日终记录" }}
        />
      </Card>
    </>
  );
}
