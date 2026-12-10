import { Card, Typography } from "antd";
import ChangePasswordForm from "../components/ChangePasswordForm.jsx";

export default function ChangePasswordPage() {
  return (
    <div className="login-shell">
      <Card className="login-card" bordered={false}>
        <Typography.Title level={4}>首次登录需修改密码</Typography.Title>
        <Typography.Paragraph type="secondary">
          初始密码由管理员设置，修改后即可进入系统。
        </Typography.Paragraph>
        <ChangePasswordForm />
      </Card>
    </div>
  );
}
