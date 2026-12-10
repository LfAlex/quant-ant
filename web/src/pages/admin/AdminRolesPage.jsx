import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Alert, Button, Card, Checkbox, Divider, Form, Input, Modal, Popconfirm, Space, Table, Tag, Typography, message,
} from "antd";
import { PlusOutlined, ReloadOutlined } from "@ant-design/icons";
import { adminApi, errorText } from "../../api.js";

export default function AdminRolesPage() {
  const [roles, setRoles] = useState([]);
  const [menus, setMenus] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [editing, setEditing] = useState(null);
  const [assigning, setAssigning] = useState(null);
  const [checked, setChecked] = useState([]);
  const [createForm] = Form.useForm();
  const [editForm] = Form.useForm();

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [roleRows, menuRows] = await Promise.all([adminApi.roles(), adminApi.menus()]);
      setRoles(roleRows);
      setMenus(menuRows);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const groupedMenus = useMemo(() => {
    const groups = new Map();
    for (const menu of menus) {
      if (!groups.has(menu.group_code)) {
        groups.set(menu.group_code, { label: menu.group_label, options: [] });
      }
      groups.get(menu.group_code).options.push({
        label: `${menu.label}（${menu.code}）`,
        value: menu.menu_id,
        disabled: menu.admin_only || !menu.visible,
      });
    }
    return [...groups.values()];
  }, [menus]);

  const submitCreate = async () => {
    const values = await createForm.validateFields();
    try {
      await adminApi.createRole(values);
      message.success("角色已创建");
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
      await adminApi.updateRole(editing.role_id, values);
      message.success("角色已更新");
      setEditing(null);
      load();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const submitAssign = async () => {
    try {
      await adminApi.setRoleMenus(assigning.role_id, checked);
      message.success("菜单权限已保存");
      setAssigning(null);
      load();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const removeRole = async (role) => {
    try {
      await adminApi.deleteRole(role.role_id);
      message.success("角色已删除");
      load();
    } catch (err) {
      message.error(errorText(err));
    }
  };

  const columns = [
    { title: "编码", dataIndex: "code", width: 140 },
    { title: "名称", dataIndex: "name", width: 160 },
    { title: "说明", dataIndex: "description" },
    {
      title: "类型",
      key: "type",
      width: 130,
      render: (_, row) => (
        <Space size={4}>
          {row.is_super ? <Tag color="gold">超管</Tag> : null}
          {row.is_system ? <Tag color="blue">系统</Tag> : null}
          {!row.is_super && !row.is_system ? <Tag>自定义</Tag> : null}
        </Space>
      ),
    },
    { title: "用户数", dataIndex: "user_count", width: 90 },
    {
      title: "操作",
      key: "actions",
      width: 240,
      render: (_, row) => (
        <Space size={4}>
          <Button size="small" type="link" onClick={() => {
            setEditing(row);
            editForm.setFieldsValue({ name: row.name, description: row.description });
          }}>编辑</Button>
          <Button
            size="small"
            type="link"
            disabled={row.is_super}
            onClick={() => {
              setAssigning(row);
              setChecked(row.menu_ids || []);
            }}
          >
            分配菜单
          </Button>
          <Popconfirm
            title="删除角色？"
            disabled={row.is_system || row.is_super}
            onConfirm={() => removeRole(row)}
          >
            <Button size="small" type="link" danger disabled={row.is_system || row.is_super}>删除</Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <>
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
      <Card
        title="角色列表"
        extra={(
          <Space>
            <Button icon={<ReloadOutlined />} onClick={load}>刷新</Button>
            <Button type="primary" icon={<PlusOutlined />} onClick={() => setCreateOpen(true)}>新建角色</Button>
          </Space>
        )}
      >
        <Table rowKey="role_id" size="small" loading={loading} columns={columns} dataSource={roles} pagination={false} />
      </Card>

      <Modal title="新建角色" open={createOpen} onOk={submitCreate} onCancel={() => setCreateOpen(false)} destroyOnClose>
        <Form form={createForm} layout="vertical">
          <Form.Item name="code" label="角色编码" rules={[{ required: true, message: "请输入编码" }]}>
            <Input placeholder="2~32 位小写字母/数字/下划线，字母开头" />
          </Form.Item>
          <Form.Item name="name" label="角色名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="description" label="说明">
            <Input.TextArea rows={3} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal title={`编辑角色：${editing?.code || ""}`} open={Boolean(editing)} onOk={submitEdit} onCancel={() => setEditing(null)} destroyOnClose>
        <Form form={editForm} layout="vertical">
          <Form.Item name="name" label="角色名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="description" label="说明">
            <Input.TextArea rows={3} />
          </Form.Item>
        </Form>
      </Modal>

      <Modal
        title={`分配菜单：${assigning?.name || ""}`}
        open={Boolean(assigning)}
        onOk={submitAssign}
        onCancel={() => setAssigning(null)}
        width={640}
        destroyOnClose
      >
        <Typography.Paragraph type="secondary">
          勾选该角色可见的菜单。系统管理菜单仅超级管理员可见，不可授予其他角色。
        </Typography.Paragraph>
        <Checkbox.Group value={checked} onChange={setChecked} style={{ width: "100%" }}>
          {groupedMenus.map((group, index) => (
            <div key={group.label}>
              {index > 0 ? <Divider style={{ margin: "8px 0" }} /> : null}
              <Typography.Text strong>{group.label}</Typography.Text>
              <div style={{ marginTop: 6 }}>
                <Space direction="vertical" size={4}>
                  {group.options.map((option) => (
                    <Checkbox key={option.value} value={option.value} disabled={option.disabled}>
                      {option.label}
                    </Checkbox>
                  ))}
                </Space>
              </div>
            </div>
          ))}
        </Checkbox.Group>
      </Modal>
    </>
  );
}
