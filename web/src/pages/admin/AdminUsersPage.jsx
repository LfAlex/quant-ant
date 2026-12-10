import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert, Button, Card, Form, Input, Modal, Select, Space, Switch, Table, Tag, message,
} from "antd";
import { PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { adminApi, errorText } from "../../api.js";

export default function AdminUsersPage() {
  const [users, setUsers] = useState([]);
  const [roles, setRoles] = useState([]);
  const [audit, setAudit] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [resetting, setResetting] = useState(null);
  const [createForm] = Form.useForm();
  const [editForm] = Form.useForm();
  const [resetForm] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [userRows, roleRows, auditRows] = await Promise.all([
        adminApi.users(), adminApi.roles(), adminApi.audit(30),
      ]);
      setUsers(userRows);
      setRoles(roleRows);
      setAudit(auditRows);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const roleOptions = useMemo(
    () => roles.map((role) => ({ value: role.code, label: `${role.name}（${role.code}）` })),
    [roles],
  );

  const submitCreate = async () => {
    const values = await createForm.validateFields();
    try {
      await adminApi.createUser(values);
      message.success("用户已创建");
      setCreateOpen(false);
      createForm.resetFields();
      load();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const submitEdit = async () => {
    const values = await editForm.validateFields();
    try {
      await adminApi.updateUser(editing.user_id, {
        display_name: values.display_name,
        role_code: values.role_code,
        is_active: values.is_active,
      });
      message.success("用户已更新");
      setEditing(null);
      load();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const submitReset = async () => {
    const values = await resetForm.validateFields();
    try {
      await adminApi.resetPassword(resetting.user_id, values.password);
      message.success("密码已重置，用户下次登录需改密");
      setResetting(null);
      resetForm.resetFields();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const columns = [
    { title: "用户名", dataIndex: "username" },
    { title: "显示名", dataIndex: "display_name" },
    {
      title: "角色",
      dataIndex: "role_name",
      render: (value, row) => (
        <Space size={4}>
          <Tag color={row.is_super ? "gold" : "blue"}>{value}</Tag>
          {row.is_super ? <Tag color="gold">超管</Tag> : null}
        </Space>
      ),
    },
    {
      title: "状态",
      dataIndex: "is_active",
      render: (value) => (value ? <Tag color="green">启用</Tag> : <Tag color="red">停用</Tag>),
    },
    {
      title: "需改密",
      dataIndex: "must_change_password",
      render: (value) => (value ? <Tag color="orange">是</Tag> : "-"),
    },
    {
      title: "最后登录",
      dataIndex: "last_login_at",
      render: (value) => (value ? String(value).replace("T", " ").slice(0, 19) : "-"),
    },
    {
      title: "操作",
      key: "actions",
      width: 180,
      render: (_, row) => (
        <Space size={4}>
          <Button size="small" type="link" onClick={() => {
            setEditing(row);
            editForm.setFieldsValue({
              display_name: row.display_name,
              role_code: row.role_code,
              is_active: row.is_active,
            });
          }}>编辑</Button>
          <Button size="small" type="link" onClick={() => setResetting(row)}>重置密码</Button>
        </Space>
      ),
    },
  ];

  const auditColumns = [
    { title: "时间", dataIndex: "created_at", width: 170, render: (v) => String(v).replace("T", " ").slice(0, 19) },
    { title: "操作人", dataIndex: "actor", width: 120 },
    { title: "动作", dataIndex: "action", width: 180 },
    { title: "对象", dataIndex: "target", width: 140 },
    { title: "详情", dataIndex: "detail", render: (v) => (v ? JSON.stringify(v) : "-") },
  ];

  return (
    <>
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
      <Card
        title="用户列表"
        extra={(
          <Space>
            <Button icon={<ReloadOutlined />} onClick={load}>刷新</Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>
              新建用户
            </Button>
          </Space>
        )}
      >
        <Table rowKey="user_id" size="small" loading={loading} columns={columns} dataSource={users} pagination={false} />
      </Card>
      <Card title="操作审计" style={{ marginTop: 16 }}>
        <Table rowKey="log_id" size="small" columns={auditColumns} dataSource={audit} pagination={false} />
      </Card>

      <Modal title="新建用户" open={createOpen} onOk={submitCreate} onCancel={() => setCreateOpen(false)} destroyOnClose>
        <Form form={createForm} layout="vertical" initialValues={{ role_code: "default" }}>
          <Form.Item name="username" label="用户名" rules={[{ required: true, message: "请输入用户名" }]}>
            <Input placeholder="3~32 位字母/数字/下划线" />
          </Form.Item>
          <Form.Item name="display_name" label="显示名">
            <Input placeholder="可选，默认与用户名一致" />
          </Form.Item>
          <Form.Item name="password" label="初始密码" rules={[{ required: true }, { min: 8, message: "至少 8 位" }]}>
            <Input.Password />
          </Form.Item>
          <Form.Item name="role_code" label="角色" rules={[{ required: true }]}>
            <Select options={roleOptions} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal title={`编辑用户：${editing?.username || ""}`} open={Boolean(editing)} onOk={submitEdit} onCancel={() => setEditing(null)} destroyOnClose>
        <Form form={editForm} layout="vertical">
          <Form.Item name="display_name" label="显示名" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="role_code" label="角色" rules={[{ required: true }]}>
            <Select options={roleOptions} />
          </Form.Item>
          <Form.Item name="is_active" label="启用" valuePropName="checked">
            <Switch />
          </Form.Item>
        </Form>
      </Modal>

      <Modal title={`重置密码：${resetting?.username || ""}`} open={Boolean(resetting)} onOk={submitReset} onCancel={() => setResetting(null)} destroyOnClose>
        <Form form={resetForm} layout="vertical">
          <Form.Item name="password" label="新密码" rules={[{ required: true }, { min: 8, message: "至少 8 位" }]}>
            <Input.Password />
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
