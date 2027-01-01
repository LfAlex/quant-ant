import { lazy, Suspense, useEffect, useMemo, useState } from "react";
import { BrowserRouter, Navigate, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import {
  Badge,
  Breadcrumb,
  Button,
  ConfigProvider,
  Dropdown,
  Layout,
  Menu,
  Modal,
  Result,
  Space,
  Spin,
  Typography,
} from "antd";
import zhCN from "antd/es/locale/zh_CN";
import {
  ControlOutlined,
  DashboardOutlined,
  ExperimentOutlined,
  FundOutlined,
  LogoutOutlined,
  SettingOutlined,
  StockOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { api } from "./api.js";
import { focusPopupContainer } from "./focusPopup.js";
import { AuthProvider, useAuth } from "./auth/AuthContext.jsx";
import ChangePasswordForm from "./components/ChangePasswordForm.jsx";
import TabBar, { canAccessPath, useAppTabs } from "./components/TabBar.jsx";
import StockDrawerProvider from "./components/StockKLineDrawer.jsx";
import LoginPage from "./pages/LoginPage.jsx";
import ChangePasswordPage from "./pages/ChangePasswordPage.jsx";

const BriefPage = lazy(() => import("./pages/BriefPage.jsx"));
const SignalsPage = lazy(() => import("./pages/SignalsPage.jsx"));
const FactorsPage = lazy(() => import("./pages/FactorsPage.jsx"));
const BacktestPage = lazy(() => import("./pages/BacktestPage.jsx"));
const StrategyPage = lazy(() => import("./pages/StrategyPage.jsx"));
const StrategyLibraryPage = lazy(() => import("./pages/StrategyLibraryPage.jsx"));
const ReplayPage = lazy(() => import("./pages/ReplayPage.jsx"));
const MarketPage = lazy(() => import("./pages/MarketPage.jsx"));
const MarketVolumePage = lazy(() => import("./pages/MarketVolumePage.jsx"));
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
const PortfolioPage = lazy(() => import("./pages/PortfolioPage.jsx"));
const AlertsPage = lazy(() => import("./pages/AlertsPage.jsx"));
const DataQualityPage = lazy(() => import("./pages/DataQualityPage.jsx"));
const ResearchPage = lazy(() => import("./pages/ResearchPage.jsx"));
const LabCampaignsPage = lazy(() => import("./pages/LabCampaignsPage.jsx"));
const LabCampaignPage = lazy(() => import("./pages/LabCampaignPage.jsx"));
const LabTrialPage = lazy(() => import("./pages/LabTrialPage.jsx"));
const LabPublishPage = lazy(() => import("./pages/LabPublishPage.jsx"));
const FactorOperations = lazy(() => import("./pages/FactorOperations.jsx"));
const AiReviewPage = lazy(() => import("./pages/AiReviewPage.jsx"));
const AdminUsersPage = lazy(() => import("./pages/admin/AdminUsersPage.jsx"));
const AdminRolesPage = lazy(() => import("./pages/admin/AdminRolesPage.jsx"));
const AdminMenusPage = lazy(() => import("./pages/admin/AdminMenusPage.jsx"));
const AdminPipelineLockPage = lazy(() => import("./pages/admin/AdminPipelineLockPage.jsx"));

const { Header, Sider, Content } = Layout;

const GROUP_ICONS = {
  overview: <DashboardOutlined />,
  stocks: <StockOutlined />,
  strategy: <ExperimentOutlined />,
  market: <FundOutlined />,
  tasks: <ControlOutlined />,
  admin: <SettingOutlined />,
};

// 静态导航仅作为未登录/测试时的兜底，实际菜单以服务端返回为准。
const NAV_GROUPS = [
  {
    key: "overview",
    icon: <DashboardOutlined />,
    label: "总览",
    children: [{ key: "/brief", label: "每日简报" }],
  },
  {
    key: "stocks",
    icon: <StockOutlined />,
    label: "股票研究",
    children: [
      { key: "/signals", label: "选股榜单" },
      { key: "/watchlist", label: "自选股" },
      { key: "/kline-training", label: "K 线训练" },
      { key: "/decision", label: "决策仪表盘" },
      { key: "/ai-review", label: "AI 复盘看板" },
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
      { key: "/strategy-library", label: "战法库" },
      { key: "/lab", label: "AI 研究" },
      { key: "/lab/publish", label: "发布中心" },
      { key: "/lab/rollouts", label: "因子升级" },
      { key: "/lab/backfill", label: "因子回填" },
      { key: "/backtest", label: "回测报告" },
      { key: "/portfolio", label: "模拟组合" },
      { key: "/research", label: "研究笔记" },
    ],
  },
  {
    key: "market",
    icon: <FundOutlined />,
    label: "市场复盘",
    children: [
      { key: "/market", label: "市场分析" },
      { key: "/market-volume", label: "市场量能" },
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
      { key: "/data-quality", label: "数据质量" },
      { key: "/alerts", label: "提醒中心" },
    ],
  },
  {
    key: "admin",
    icon: <SettingOutlined />,
    label: "系统管理",
    children: [
      { key: "/admin/users", label: "用户管理" },
      { key: "/admin/roles", label: "角色管理" },
      { key: "/admin/menus", label: "菜单管理" },
      { key: "/admin/pipeline-lock", label: "日终锁管理" },
    ],
  },
];

const DEFAULT_NAVIGATION = {
  selectedKey: "/signals",
  groupKey: "stocks",
  groupLabel: "股票研究",
  title: "选股榜单",
};

export function buildNavGroups(menus) {
  const groups = new Map();
  for (const menu of menus) {
    if (!groups.has(menu.group_code)) {
      groups.set(menu.group_code, {
        key: menu.group_code,
        icon: GROUP_ICONS[menu.group_code] || null,
        label: menu.group_label,
        children: [],
      });
    }
    groups.get(menu.group_code).children.push({ key: menu.path, label: menu.label });
  }
  return [...groups.values()];
}

export function navigationForPath(pathname, navGroups = NAV_GROUPS) {
  if (pathname.startsWith("/stocks/")) {
    return { ...DEFAULT_NAVIGATION, selectedKey: null, title: "个股详情" };
  }
  const children = navGroups.flatMap((group) => (
    group.children.map((child) => ({ group, child }))
  ));
  const labDetail = /^\/lab\/(campaigns|trials)\//.exec(pathname);
  if (labDetail) {
    const lab = children.find(({ child }) => child.key === "/lab");
    return {
      selectedKey: "/lab",
      groupKey: lab?.group.key || "strategy",
      groupLabel: lab?.group.label || "策略研究",
      title: labDetail[1] === "trials" ? "候选详情" : "项目详情",
    };
  }
  // 先精确匹配；前缀匹配取最长 key，避免 /market-volume 被 /market 抢先命中
  const matched =
    children.find(({ child }) => child.key === pathname) ||
    children
      .filter(({ child }) => pathname.startsWith(child.key))
      .sort((a, b) => b.child.key.length - a.child.key.length)[0];
  if (matched) {
    return {
      selectedKey: matched.child.key,
      groupKey: matched.group.key,
      groupLabel: matched.group.label,
      title: matched.child.label,
    };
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

  return <Badge status={health.status} text={<span className="health-badge-text">{health.label}</span>} />;
}

function UserMenu() {
  const auth = useAuth();
  const [pwdOpen, setPwdOpen] = useState(false);
  const items = [
    { key: "password", icon: <UserOutlined />, label: "修改密码" },
    { type: "divider" },
    { key: "logout", icon: <LogoutOutlined />, label: "退出登录", danger: true },
  ];
  return (
    <>
      <Dropdown
        trigger={["click"]}
        menu={{
          items,
          onClick: ({ key }) => {
            if (key === "password") setPwdOpen(true);
            if (key === "logout") auth.logout();
          },
        }}
      >
        <Button type="text" className="user-menu-button">
          <Space size={6}>
            <UserOutlined />
            <span className="user-menu-name">{auth.user?.display_name || auth.user?.username}</span>
            <Typography.Text className="user-menu-role" type="secondary" style={{ fontSize: 12 }}>
              {auth.user?.role_name || ""}
            </Typography.Text>
          </Space>
        </Button>
      </Dropdown>
      <Modal
        title="修改密码"
        open={pwdOpen}
        footer={null}
        onCancel={() => setPwdOpen(false)}
        destroyOnClose
      >
        <ChangePasswordForm onSuccess={() => setPwdOpen(false)} />
      </Modal>
    </>
  );
}

function Shell() {
  const auth = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const navGroups = useMemo(() => buildNavGroups(auth.menus), [auth.menus]);
  const navigation = useMemo(
    () => navigationForPath(location.pathname, navGroups),
    [location.pathname, navGroups]
  );
  const [openKeys, setOpenKeys] = useState([navigation.groupKey]);
  const { tabs, close, closeCurrent, closeOthers, closeAll } = useAppTabs({
    user: auth.user,
    menus: auth.menus,
  });
  const fallbackPath = auth.menus[0]?.path || "/signals";
  const allowed = location.pathname === "/"
    || canAccessPath(location.pathname, new Set(auth.menus.map((m) => m.path)));

  useEffect(() => {
    setOpenKeys((keys) => (
      keys.includes(navigation.groupKey) ? keys : [...keys, navigation.groupKey]
    ));
  }, [navigation.groupKey]);

  return (
    <Layout className="app-shell">
      <Sider width={208} className="app-sider" breakpoint="lg" collapsedWidth={0}>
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
          items={navGroups}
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
            <UserMenu />
          </Space>
        </Header>
        <TabBar
          tabs={tabs}
          onSelect={navigate}
          onClose={close}
          onCloseCurrent={closeCurrent}
          onCloseOthers={closeOthers}
          onCloseAll={closeAll}
        />
        <Content className="app-content">
          <Suspense fallback={<Spin style={{ display: "block", padding: 96, textAlign: "center" }} />}>
            {allowed ? (
              <Routes>
                <Route path="/" element={<Navigate to={fallbackPath} replace />} />
                <Route path="/brief" element={<BriefPage />} />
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
                <Route path="/portfolio" element={<PortfolioPage />} />
                <Route path="/research" element={<ResearchPage />} />
                <Route path="/ai-review" element={<AiReviewPage />} />
                <Route path="/strategy" element={<StrategyPage />} />
                <Route path="/strategy-library" element={<StrategyLibraryPage />} />
                <Route path="/lab" element={<LabCampaignsPage />} />
                <Route path="/lab/campaigns/:campaignId" element={<LabCampaignPage />} />
                <Route path="/lab/trials/:trialId" element={<LabTrialPage />} />
                <Route path="/lab/publish" element={<LabPublishPage />} />
                <Route path="/lab/rollouts" element={<FactorOperations key="rollouts" />} />
                <Route path="/lab/backfill" element={<FactorOperations key="backfill" backfill />} />
                <Route path="/replay" element={<ReplayPage />} />
                <Route path="/market" element={<MarketPage />} />
                <Route path="/market-volume" element={<MarketVolumePage />} />
                <Route path="/workbench" element={<WorkbenchPage />} />
                <Route path="/tasks" element={<TasksPage />} />
                <Route path="/alerts" element={<AlertsPage />} />
                <Route path="/data-quality" element={<DataQualityPage />} />
                <Route path="/agent" element={<AgentPage />} />
                <Route path="/social" element={<SocialPage />} />
                <Route path="/admin/users" element={<AdminUsersPage />} />
                <Route path="/admin/roles" element={<AdminRolesPage />} />
                <Route path="/admin/menus" element={<AdminMenusPage />} />
                <Route path="/admin/pipeline-lock" element={<AdminPipelineLockPage />} />
                <Route path="*" element={<Navigate to={fallbackPath} replace />} />
              </Routes>
            ) : (
              <Result
                status="403"
                title="无权访问该页面"
                subTitle="当前账号未被分配该菜单权限，请联系管理员。"
                extra={<Button type="primary" onClick={() => navigate(fallbackPath)}>返回可用页面</Button>}
              />
            )}
          </Suspense>
        </Content>
      </Layout>
    </Layout>
  );
}

function AppGate() {
  const auth = useAuth();
  if (auth.phase === "loading") {
    return <Spin style={{ display: "block", padding: 160, textAlign: "center" }} />;
  }
  if (auth.phase === "anonymous" || !auth.user) {
    return <LoginPage />;
  }
  if (auth.user.must_change_password) {
    return <ChangePasswordPage />;
  }
  return (
    <StockDrawerProvider>
      <Shell />
    </StockDrawerProvider>
  );
}

export default function App() {
  return (
    <ConfigProvider
      locale={zhCN}
      getPopupContainer={focusPopupContainer}
      theme={{
        token: {
          colorPrimary: "#2f6fed",
          borderRadius: 8,
          colorBgLayout: "#f3f5f9",
        },
      }}
    >
      <BrowserRouter>
        <AuthProvider>
          <AppGate />
        </AuthProvider>
      </BrowserRouter>
    </ConfigProvider>
  );
}
