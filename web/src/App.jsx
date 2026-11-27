import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { Badge, Breadcrumb, ConfigProvider, Layout, Menu, Space, Spin, Typography } from "antd";
import zhCN from "antd/es/locale/zh_CN";
import {
  ControlOutlined,
  ExperimentOutlined,
  FundOutlined,
  StockOutlined,
} from "@ant-design/icons";
import { api } from "./api.js";

const SignalsPage = lazy(() => import("./pages/SignalsPage.jsx"));
const FactorsPage = lazy(() => import("./pages/FactorsPage.jsx"));
const BacktestPage = lazy(() => import("./pages/BacktestPage.jsx"));
const StrategyPage = lazy(() => import("./pages/StrategyPage.jsx"));
const ReplayPage = lazy(() => import("./pages/ReplayPage.jsx"));
const MarketPage = lazy(() => import("./pages/MarketPage.jsx"));
const DecisionPage = lazy(() => import("./pages/DecisionPage.jsx"));
const WorkbenchPage = lazy(() => import("./pages/WorkbenchPage.jsx"));
const AgentPage = lazy(() => import("./pages/AgentPage.jsx"));
const WatchlistPage = lazy(() => import("./pages/WatchlistPage.jsx"));
const StockDetailPage = lazy(() => import("./pages/StockDetailPage.jsx"));
const KlineTrainingPage = lazy(() => import("./pages/KlineTrainingPage.jsx"));
const KlineTrainingSessionPage = lazy(() => import("./pages/KlineTrainingPage.jsx").then((module) => ({
  default: module.KlineTrainingSessionPage,
})));
const TasksPage = lazy(() => import("./pages/TasksPage.jsx"));
const SocialPage = lazy(() => import("./pages/SocialPage.jsx"));

const { Header, Sider, Content } = Layout;

const NAV_GROUPS = [
  {
    key: "stocks",
    icon: <StockOutlined />,
    label: "股票研究",
    children: [
      { key: "/signals", label: "选股榜单" },
      { key: "/watchlist", label: "自选股" },
      { key: "/kline-training", label: "K 线训练" },
      { key: "/decision", label: "决策仪表盘" },
      { key: "/agent", label: "智能问股" },
    ],
  },
  {
    key: "strategy",
    icon: <ExperimentOutlined />,
    label: "策略研究",
    children: [
      { key: "/factors", label: "因子管理" },
      { key: "/strategy", label: "策略配置" },
      { key: "/backtest", label: "回测报告" },
    ],
  },
  {
    key: "market",
    icon: <FundOutlined />,
    label: "市场复盘",
    children: [
      { key: "/market", label: "市场分析" },
      { key: "/replay", label: "复盘归因" },
      { key: "/social", label: "社区舆情" },
    ],
  },
  {
    key: "tasks",
    icon: <ControlOutlined />,
    label: "任务管理",
    children: [
      { key: "/workbench", label: "任务配置" },
      { key: "/tasks", label: "执行中心" },
    ],
  },
];

const DEFAULT_NAVIGATION = {
  selectedKey: "/signals",
  groupKey: "stocks",
  groupLabel: "股票研究",
  title: "选股榜单",
};

function navigationForPath(pathname) {
  if (pathname.startsWith("/stocks/")) {
    return { ...DEFAULT_NAVIGATION, selectedKey: null, title: "个股详情" };
  }
  for (const group of NAV_GROUPS) {
    const item = group.children.find((child) => pathname.startsWith(child.key));
    if (item) {
      return {
        selectedKey: item.key,
        groupKey: group.key,
        groupLabel: group.label,
        title: item.label,
      };
    }
  }
  return DEFAULT_NAVIGATION;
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
  const navigation = useMemo(() => navigationForPath(location.pathname), [location.pathname]);
  const [openKeys, setOpenKeys] = useState([navigation.groupKey]);

  useEffect(() => {
    setOpenKeys((keys) => (
      keys.includes(navigation.groupKey) ? keys : [...keys, navigation.groupKey]
    ));
  }, [navigation.groupKey]);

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
          selectedKeys={navigation.selectedKey ? [navigation.selectedKey] : []}
          openKeys={openKeys}
          items={NAV_GROUPS}
          onOpenChange={setOpenKeys}
          onClick={({ key }) => navigate(key)}
        />
      </Sider>
      <Layout>
        <Header className="app-header">
          <Breadcrumb
            items={[
              { title: navigation.groupLabel },
              {
                title: (
                  <Typography.Text strong style={{ fontSize: 18 }}>
                    {navigation.title}
                  </Typography.Text>
                ),
              },
            ]}
          />
          <Space size="large">
            <HealthBadge />
            <Typography.Text type="secondary">本地 127.0.0.1</Typography.Text>
          </Space>
        </Header>
        <Content className="app-content">
          <Suspense fallback={<Spin style={{ display: "block", padding: 96, textAlign: "center" }} />}>
            <Routes>
              <Route path="/" element={<Navigate to="/signals" replace />} />
              <Route path="/signals" element={<SignalsPage />} />
              <Route path="/watchlist" element={<WatchlistPage />} />
              <Route path="/kline-training" element={<KlineTrainingPage />} />
              <Route path="/kline-training/replay/:sessionId" element={<KlineTrainingSessionPage replay />} />
              <Route path="/kline-training/:sessionId" element={<KlineTrainingSessionPage />} />
              <Route path="/stocks/:symbol" element={<StockDetailPage />} />
              <Route path="/decision" element={<DecisionPage />} />
              <Route path="/factors" element={<FactorsPage />} />
              <Route path="/backtest" element={<BacktestPage />} />
              <Route path="/backtest/:runId" element={<BacktestPage />} />
              <Route path="/strategy" element={<StrategyPage />} />
              <Route path="/replay" element={<ReplayPage />} />
              <Route path="/market" element={<MarketPage />} />
              <Route path="/workbench" element={<WorkbenchPage />} />
              <Route path="/tasks" element={<TasksPage />} />
              <Route path="/agent" element={<AgentPage />} />
              <Route path="/social" element={<SocialPage />} />
              <Route path="*" element={<Navigate to="/signals" replace />} />
            </Routes>
          </Suspense>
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
