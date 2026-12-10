import { useCallback, useEffect, useState } from "react";
import {
  Alert, Button, Card, Form, Input, InputNumber, Modal, Space, Switch, Table, Tag, message,
} from "antd";
import { ReloadOutlined } from "@ant-design/icons";
import { adminApi, errorText } from "../../api.js";

export default function AdminMenusPage() {
  const [menus, setMenus] = useState([]);
  const [audit, setAudit] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [editing, setEditing] = useState(null);
  const [form] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [menuRows, auditRows] = await Promise.all([adminApi.menus(), adminApi.audit(50)]);
      setMenus(menuRows);
      setAudit(auditRows);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const toggleVisible = async (row, visible) => {
    try {
      await adminApi.updateMenu(row.menu_id, { visible });
      setMenus((prev) => prev.map((menu) => (
        menu.menu_id === row.menu_id ? { ...menu, visible } : menu
      )));
      message.success(visible ? "菜单已显示" : "菜单已隐藏");
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const submitEdit = async () => {
    const values = await form.validateFields();
    try {
      await adminApi.updateMenu(editing.menu_id, values);
      message.success("菜单已更新");
      setEditing(null);
      load();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const columns = [
    { title: "分组", dataIndex: "group_label", width: 110, render: (v, row) => `${v}（${row.group_sort}）` },
    { title: "菜单", dataIndex: "label", width: 140 },
    { title: "编码", dataIndex: "code", width: 180 },
    { title: "路径", dataIndex: "path", width: 160 },
    { title: "排序", dataIndex: "sort", width: 80 },
    {
      title: "超管专属",
      dataIndex: "admin_only",
      width: 100,
      render: (value) => (value ? <Tag color="gold">是</Tag> : "-"),
    },
    {
      title: "显示",
      dataIndex: "visible",
      width: 90,
      render: (value, row) => (
        <Switch size="small" checked={value} onChange={(checked) => toggleVisible(row, checked)} />
      ),
    },
    {
      title: "操作",
      key: "actions",
      render: (_, row) => (
        <Button size="small" type="link" onClick={() => {
          setEditing(row);
          form.setFieldsValue({
            label: row.label,
            sort: row.sort,
            group_sort: row.group_sort,
            visible: row.visible,
          });
        }}>编辑</Button>
      ),
    },
  ];

  const auditColumns = [
    { title: "时间", dataIndex: "created_at", width: 170, render: (v) => String(v).replace("T", " ").slice(0, 19) },
    { title: "操作人", dataIndex: "actor", width: 120 },
    { title: "动作", dataIndex: "action", width: 180 },
    { title: "对象", dataIndex: "target", width: 160 },
    { title: "详情", dataIndex: "detail", render: (v) => (v ? JSON.stringify(v) : "-") },
  ];

  return (
    <>
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
      <Card
        title="菜单列表"
        extra={<Button icon={<ReloadOutlined />} onClick={load}>刷新</Button>}
      >
        <Table rowKey="menu_id" size="small" loading={loading} columns={columns} dataSource={menus} pagination={false} />
      </Card>
      <Card title="操作审计" style={{ marginTop: 16 }}>
        <Table rowKey="log_id" size="small" columns={auditColumns} dataSource={audit} pagination={false} />
      </Card>

      <Modal title={`编辑菜单：${editing?.code || ""}`} open={Boolean(editing)} onOk={submitEdit} onCancel={() => setEditing(null)} destroyOnClose>
        <Form form={form} layout="vertical">
          <Form.Item name="label" label="显示名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Space size="large">
            <Form.Item name="sort" label="组内排序">
              <InputNumber min={0} max={999} />
            </Form.Item>
            <Form.Item name="group_sort" label="分组排序">
              <InputNumber min={0} max={999} />
            </Form.Item>
            <Form.Item name="visible" label="显示" valuePropName="checked">
              <Switch />
            </Form.Item>
          </Space>
        </Form>
      </Modal>
    </>
  );
}
