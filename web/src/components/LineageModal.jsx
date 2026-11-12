import { useState } from "react";
import {
  Alert,
  Button,
  Descriptions,
  Empty,
  Modal,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
  message,
} from "antd";
import { api, errorText } from "../api.js";

const CONSISTENCY = {
  true: { type: "success", label: "血缘一致" },
  false: { type: "warning", label: "血缘不一致" },
  null: { type: "default", label: "无法校验" },
};

const FACTOR_COLUMNS = [
  {
    title: "因子",
    dataIndex: "factor_name",
    render: (value, row) => (
      <Space size={4}>
        <span>{value}</span>
        <Tag color={row.lineage_found ? "success" : "error"}>
          {row.lineage_found ? `v${row.factor_version}` : "无血缘"}
        </Tag>
        {row.expected_version != null && row.expected_version !== row.factor_version ? (
          <Tag color="warning">应为 v{row.expected_version}</Tag>
        ) : null}
      </Space>
    ),
  },
  {
    title: "快照日",
    dataIndex: "data_snapshot_date",
    width: 120,
    render: (value) => value || "-",
  },
  {
    title: "输入哈希",
    dataIndex: "input_hash",
    width: 150,
    render: (value) =>
      value ? (
        <Typography.Text code copyable={{ text: value }}>
          {value.slice(0, 10)}
        </Typography.Text>
      ) : (
        "-"
      ),
  },
  {
    title: "输出哈希",
    dataIndex: "output_hash",
    width: 150,
    render: (value) =>
      value ? (
        <Typography.Text code copyable={{ text: value }}>
          {value.slice(0, 10)}
        </Typography.Text>
      ) : (
        "-"
      ),
  },
];

export default function LineageModal({ strategyId, buttonText = "血缘/重放" }) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState(null);
  const [replay, setReplay] = useState(null);
  const [replayLoading, setReplayLoading] = useState(false);

  const openModal = async () => {
    setOpen(true);
    setLoading(true);
    setReplay(null);
    try {
      const payload = await api.get(`/api/lineage/${strategyId}`);
      setData(payload);
    } catch (error) {
      message.error(`加载血缘失败：${errorText(error)}`);
    } finally {
      setLoading(false);
    }
  };

  const handleReplay = async () => {
    setReplayLoading(true);
    try {
      const payload = await api.post("/api/replay", { strategy_id: strategyId });
      setReplay(payload);
    } catch (error) {
      message.error(`重放校验失败：${errorText(error)}`);
    } finally {
      setReplayLoading(false);
    }
  };

  const consistency = replay
    ? CONSISTENCY[String(replay.consistent)] || CONSISTENCY.null
    : null;

  return (
    <>
      <Button size="small" onClick={openModal} disabled={!strategyId}>
        {buttonText}
      </Button>
      <Modal
        title={`血缘 · ${data?.name ?? ""}${data ? ` v${data.version}` : ""}`}
        open={open}
        width={880}
        onCancel={() => setOpen(false)}
        footer={
          <Space>
            <Button onClick={() => setOpen(false)}>关闭</Button>
            <Button type="primary" loading={replayLoading} onClick={handleReplay}>
              重放校验
            </Button>
          </Space>
        }
      >
        {loading ? (
          <Spin />
        ) : data ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Descriptions size="small" column={{ xs: 1, md: 2 }}>
              <Descriptions.Item label="数据快照日">
                {data.data_snapshot_date || "-"}
              </Descriptions.Item>
              <Descriptions.Item label="配置哈希">
                {data.config_hash ? (
                  <Typography.Text code copyable={{ text: data.config_hash }}>
                    {data.config_hash.slice(0, 12)}
                  </Typography.Text>
                ) : (
                  "-"
                )}
              </Descriptions.Item>
              <Descriptions.Item label="策略版本">v{data.version}</Descriptions.Item>
              <Descriptions.Item label="状态">{data.status}</Descriptions.Item>
            </Descriptions>

            {replay ? (
              <Alert
                type={consistency.type}
                showIcon
                message={consistency.label}
                description={
                  replay.notes?.length ? (
                    <ul style={{ margin: 0, paddingLeft: 18 }}>
                      {replay.notes.map((note, index) => (
                        <li key={`${note}-${index}`}>{note}</li>
                      ))}
                    </ul>
                  ) : null
                }
              />
            ) : null}

            <Table
              size="small"
              rowKey="factor_name"
              dataSource={data.factors || []}
              columns={FACTOR_COLUMNS}
              pagination={false}
              locale={{ emptyText: <Empty description="策略未引用因子" /> }}
            />

            {data.corrections?.length ? (
              <Alert
                type="info"
                showIcon
                message={`数据修正 ${data.corrections.length} 条`}
                description={data.corrections
                  .slice(0, 5)
                  .map(
                    (item) =>
                      `${item.factor_name}：v${item.old_version} → v${item.new_version}（${item.correction_type}）`
                  )
                  .join("；")}
              />
            ) : null}

            <pre className="json-preview">{JSON.stringify(data.lineage || {}, null, 2)}</pre>
          </Space>
        ) : (
          <Empty description="暂无血缘数据" />
        )}
      </Modal>
    </>
  );
}
