import { useState } from "react";
import { Alert, Button, Card, Form, Input, Typography } from "antd";
import { LockOutlined, UserOutlined } from "@ant-design/icons";
import { useAuth } from "../auth/AuthContext.jsx";
import { errorText } from "../api.js";

export default function LoginPage() {
  const auth = useAuth();
  const [form] = Form.useForm();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);
  const bootstrapping = !auth.initialized;

  const onFinish = async (values) => {
    setSubmitting(true);
    setError(null);
    try {
      if (bootstrapping) {
        await auth.bootstrap({
          username: values.username,
          password: values.password,
          display_name: values.display_name || "",
        });
      } else {
        await auth.login(values.username, values.password);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="login-shell">
      <Card className="login-card" bordered={false}>
        <div className="login-brand">
          <span className="brand-mark">Q</span>
          <div>
            <div className="brand-title">quant-ant</div>
            <div className="brand-sub">A 股量化研究</div>
          </div>
        </div>
        <Typography.Title level={4} style={{ marginTop: 20 }}>
          {bootstrapping ? "初始化系统管理员" : "登录"}
        </Typography.Title>
        <Typography.Paragraph type="secondary" style={{ marginBottom: 16 }}>
          {bootstrapping
            ? "系统尚无任何用户。创建首个超级管理员后，存量本地数据将归属该账号。"
            : "请使用管理员分配的账号登录。"}
        </Typography.Paragraph>
        {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
        <Form form={form} layout="vertical" onFinish={onFinish} requiredMark={false}>
          <Form.Item
            name="username"
            label="用户名"
            rules={[{ required: true, message: "请输入用户名" }]}
          >
            <Input prefix={<UserOutlined />} autoComplete="username" placeholder="用户名" />
          </Form.Item>
          {bootstrapping ? (
            <Form.Item name="display_name" label="显示名称">
              <Input placeholder="显示名称（可选）" />
            </Form.Item>
          ) : null}
          <Form.Item
            name="password"
            label={bootstrapping ? "初始密码" : "密码"}
            rules={[
              { required: true, message: "请输入密码" },
              ...(bootstrapping ? [{ min: 8, message: "密码至少 8 位" }] : []),
            ]}
          >
            <Input.Password
              prefix={<LockOutlined />}
              autoComplete={bootstrapping ? "new-password" : "current-password"}
              placeholder={bootstrapping ? "至少 8 位" : "密码"}
            />
          </Form.Item>
          <Button type="primary" htmlType="submit" block loading={submitting}>
            {bootstrapping ? "创建并登录" : "登录"}
          </Button>
        </Form>
        {auth.error ? (
          <Alert type="warning" showIcon message={auth.error} style={{ marginTop: 16 }} />
        ) : null}
      </Card>
    </div>
  );
}
