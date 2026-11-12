import { useEffect, useMemo, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { Badge, ConfigProvider, Layout, Menu, Space, Typography } from "antd";
import zhCN from "antd/locale/zh_CN";
import {
  DashboardOutlined,
  ExperimentOutlined,
  FundOutlined,
  HistoryOutlined,
  LineChartOutlined,
  MessageOutlined,
  PlayCircleOutlined,
  SettingOutlined,
  StarOutlined,
  StockOutlined,
} from "@ant-design/icons";
import { api } from "./api.js";
import SignalsPage from "./pages/SignalsPage.jsx";
import FactorsPage from "./pages/FactorsPage.jsx";
import BacktestPage from "./pages/BacktestPage.jsx";
import StrategyPage from "./pages/StrategyPage.jsx";
import ReplayPage from "./pages/ReplayPage.jsx";
import MarketPage from "./pages/MarketPage.jsx";
import DecisionPage from "./pages/DecisionPage.jsx";
import WorkbenchPage from "./pages/WorkbenchPage.jsx";
import AgentPage from "./pages/AgentPage.jsx";
import WatchlistPage from "./pages/WatchlistPage.jsx";

const { Header, Sider, Content } = Layout;

const NAV_ITEMS = [
  { key: "/signals", icon: <StockOutlined />, label: "选股榜单" },
  { key: "/watchlist", icon: <StarOutlined />, label: "自选股" },
  { key: "/decision", icon: <DashboardOutlined />, label: "决策仪表盘" },
  { key: "/factors", icon: <ExperimentOutlined />, label: "因子诊断" },
  { key: "/backtest", icon: <LineChartOutlined />, label: "回测报告" },
  { key: "/strategy", icon: <SettingOutlined />, label: "策略配置" },
  { key: "/replay", icon: <HistoryOutlined />, label: "复盘归因" },
  { key: "/market", icon: <FundOutlined />, label: "市场分析" },
  { key: "/workbench", icon: <PlayCircleOutlined />, label: "工作台" },
  { key: "/agent", icon: <MessageOutlined />, label: "策略问股" },
];

function activeKey(pathname) {
  const match = NAV_ITEMS.find((item) => pathname.startsWith(item.key));
  return match ? match.key : "/signals";
}

function HealthBadge() {
  const [health, setHealth] = useState({ status: "loading", label: "检测中" });

  useEffect(() => {
    let cancelled = false;
    const check = async () => {
      try {
        const payload = await api.get("/healthz");
        if (!cancelled) {
          setHealth(
            payload.status === "ok"
              ? { status: "success", label: "服务正常" }
              : { status: "warning", label: "服务降级" }
          );
        }
      } catch {
        if (!cancelled) {
          setHealth({ status: "error", label: "服务离线" });
        }
      }
    };
    check();
    const timer = setInterval(check, 30000);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, []);

  return <Badge status={health.status} text={health.label} />;
}

function Shell() {
  const location = useLocation();
  const navigate = useNavigate();
  const current = useMemo(() => activeKey(location.pathname), [location.pathname]);
  const title = NAV_ITEMS.find((item) => item.key === current)?.label ?? "quant-ant";

  return (
    <Layout className="app-shell">
      <Sider width={208} className="app-sider" breakpoint="lg" collapsedWidth={64}>
        <div className="brand">
          <span className="brand-mark">Q</span>
          <div>
            <div className="brand-title">quant-ant</div>
            <div className="brand-sub">A 股量化研究</div>
          </div>
        </div>
        <Menu
          theme="dark"
          mode="inline"
          selectedKeys={[current]}
          items={NAV_ITEMS}
          onClick={({ key }) => navigate(key)}
        />
      </Sider>
      <Layout>
        <Header className="app-header">
          <Typography.Title level={4} style={{ margin: 0 }}>
            {title}
          </Typography.Title>
          <Space size="large">
            <HealthBadge />
            <Typography.Text type="secondary">本地 127.0.0.1</Typography.Text>
          </Space>
        </Header>
        <Content className="app-content">
          <Routes>
            <Route path="/" element={<Navigate to="/signals" replace />} />
            <Route path="/signals" element={<SignalsPage />} />
            <Route path="/watchlist" element={<WatchlistPage />} />
            <Route path="/decision" element={<DecisionPage />} />
            <Route path="/factors" element={<FactorsPage />} />
            <Route path="/backtest" element={<BacktestPage />} />
            <Route path="/strategy" element={<StrategyPage />} />
            <Route path="/replay" element={<ReplayPage />} />
            <Route path="/market" element={<MarketPage />} />
            <Route path="/workbench" element={<WorkbenchPage />} />
            <Route path="/agent" element={<AgentPage />} />
            <Route path="*" element={<Navigate to="/signals" replace />} />
          </Routes>
        </Content>
      </Layout>
    </Layout>
  );
}

export default function App() {
  return (
    <ConfigProvider
      locale={zhCN}
      theme={{
        token: {
          colorPrimary: "#2f6fed",
          borderRadius: 8,
          colorBgLayout: "#f3f5f9",
        },
      }}
    >
      <BrowserRouter>
        <Shell />
      </BrowserRouter>
    </ConfigProvider>
  );
}
