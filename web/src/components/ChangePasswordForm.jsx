import { useState } from "react";
import { Alert, Button, Form, Input } from "antd";
import { useAuth } from "../auth/AuthContext.jsx";
import { errorText } from "../api.js";

export default function ChangePasswordForm({ onSuccess }) {
  const auth = useAuth();
  const [form] = Form.useForm();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(null);

  const onFinish = async (values) => {
    setSubmitting(true);
    setError(null);
    try {
      await auth.changePassword(values.current_password, values.new_password);
      form.resetFields();
      onSuccess?.();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <>
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 16 }} /> : null}
      <Form form={form} layout="vertical" onFinish={onFinish} requiredMark={false}>
        <Form.Item
          name="current_password"
          label="当前密码"
          rules={[{ required: true, message: "请输入当前密码" }]}
        >
          <Input.Password autoComplete="current-password" />
        </Form.Item>
        <Form.Item
          name="new_password"
          label="新密码"
          rules={[{ required: true, message: "请输入新密码" }, { min: 8, message: "密码至少 8 位" }]}
        >
          <Input.Password autoComplete="new-password" />
        </Form.Item>
        <Form.Item
          name="confirm"
          label="确认新密码"
          dependencies={["new_password"]}
          rules={[
            { required: true, message: "请再次输入新密码" },
            ({ getFieldValue }) => ({
              validator(_, value) {
                return !value || value === getFieldValue("new_password")
                  ? Promise.resolve()
                  : Promise.reject(new Error("两次输入不一致"));
              },
            }),
          ]}
        >
          <Input.Password autoComplete="new-password" />
        </Form.Item>
        <Button type="primary" htmlType="submit" block loading={submitting}>
          保存
        </Button>
      </Form>
    </>
  );
}
