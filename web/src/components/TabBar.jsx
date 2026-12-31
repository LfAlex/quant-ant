import { useCallback, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { Button, Dropdown, Tabs, Tooltip, Typography } from "antd";
import { DownOutlined } from "@ant-design/icons";
import { api } from "../api.js";

const stockNameCache = new Map();

function storageKeyFor(user) {
  return `quant-ant:tabs:${user?.user_id ?? "anon"}`;
}

function stockSymbolOf(pathname) {
  if (!pathname.startsWith("/stocks/")) return "";
  return decodeURIComponent(pathname.split("/")[2] || "").toUpperCase();
}

export function stockTabLabel(symbol, name) {
  return name ? `${name}(${symbol})` : `个股 ${symbol}`;
}

function loadStockName(symbol) {
  if (!stockNameCache.has(symbol)) {
    const pending = api
      .get("/api/symbols/search", { q: symbol, limit: 10 })
      .then((rows) => (rows || []).find((row) => row.symbol === symbol)?.name || "")
      .catch(() => "");
    stockNameCache.set(symbol, pending);
    pending.then((name) => { if (!name) stockNameCache.delete(symbol); });
  }
  return stockNameCache.get(symbol);
}

// 同一局训练只有一种打开方式：从「训练中」进入回放（或反向）时，
// 原地替换同 session 的标签，避免出现 K 线训练局 + 训练回放两个重复窗口。
export function trainingSessionIdOf(pathname) {
  const match = /^\/kline-training\/(?:replay\/)?([^/]+)$/.exec(pathname);
  return match ? decodeURIComponent(match[1]) : "";
}

export function upsertTab(tabs, pathname, menus) {
  if (tabs.some((tab) => tab.key === pathname)) return tabs;
  const entry = { key: pathname, label: labelForPath(pathname, menus) };
  const sessionId = trainingSessionIdOf(pathname);
  if (!sessionId) return [...tabs, entry];
  const siblingIndex = tabs.findIndex((tab) => trainingSessionIdOf(tab.key) === sessionId);
  if (siblingIndex < 0) return [...tabs, entry];
  return tabs
    .map((tab, index) => (index === siblingIndex ? entry : tab))
    .filter((tab, index) => index === siblingIndex || trainingSessionIdOf(tab.key) !== sessionId);
}

function loadTabs(user) {
  try {
    const raw = window.localStorage.getItem(storageKeyFor(user));
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed)
      ? parsed.filter((tab) => tab && typeof tab.key === "string" && typeof tab.label === "string")
      : [];
  } catch {
    return [];
  }
}

function labelForPath(pathname, menus) {
  if (pathname.startsWith("/stocks/")) {
    const symbol = decodeURIComponent(pathname.split("/")[2] || "").toUpperCase();
    return symbol ? `个股 ${symbol}` : "个股详情";
  }
  if (pathname.startsWith("/kline-training/replay/")) return "训练回放";
  if (pathname.startsWith("/kline-training/")) return "K 线训练局";
  if (pathname.startsWith("/backtest/")) return "回测报告";
  if (pathname.startsWith("/lab/campaigns/")) return "研究项目详情";
  if (pathname.startsWith("/lab/trials/")) return "研究候选详情";
  const matched =
    menus.find((menu) => menu.path === pathname) ||
    menus
      .filter((menu) => pathname.startsWith(menu.path))
      .sort((left, right) => right.path.length - left.path.length)[0];
  return matched?.label || pathname;
}

export function canAccessPath(pathname, menuPaths) {
  if (menuPaths.has(pathname)) return true;
  if (pathname.startsWith("/stocks/")) return menuPaths.size > 0;
  const base = [
    "/kline-training",
    "/backtest",
    "/lab",
  ].find((prefix) => pathname.startsWith(`${prefix}/`));
  if (base) return menuPaths.has(base);
  return false;
}

function normalizedTabs(tabs) {
  // 旧版本可能把同一局训练同时存成了训练局与回放两个标签，只保留最后打开的一个。
  const lastIndex = new Map();
  tabs.forEach((tab, index) => {
    const sessionId = trainingSessionIdOf(tab.key);
    if (sessionId) lastIndex.set(sessionId, index);
  });
  return tabs.filter((tab, index) => {
    const sessionId = trainingSessionIdOf(tab.key);
    return !sessionId || lastIndex.get(sessionId) === index;
  });
}

export function useAppTabs({ user, menus }) {
  const location = useLocation();
  const navigate = useNavigate();
  const menuPaths = new Set(menus.map((menu) => menu.path));
  const fallbackPath = menus[0]?.path || "/signals";
  const [tabs, setTabs] = useState(() => normalizedTabs(loadTabs(user).filter(
    (tab) => canAccessPath(tab.key, menuPaths),
  )));

  useEffect(() => {
    try {
      window.localStorage.setItem(storageKeyFor(user), JSON.stringify(tabs));
    } catch {
      // 存储不可用时仅本次会话保留
    }
  }, [tabs, user]);

  useEffect(() => {
    // 恢复的历史标签里个股可能还是「个股 代码」占位，补一次中文名。
    const symbols = [...new Set(tabs.map((tab) => stockSymbolOf(tab.key)).filter(Boolean))];
    symbols.forEach((symbol) => {
      loadStockName(symbol).then((name) => {
        if (!name) return;
        setTabs((prev) => prev.map((tab) => (
          stockSymbolOf(tab.key) === symbol && tab.label === `个股 ${symbol}`
            ? { ...tab, label: stockTabLabel(symbol, name) }
            : tab
        )));
      });
    });
  }, []);

  useEffect(() => {
    // 权限变更后剔除不再允许的标签
    setTabs((prev) => {
      const kept = prev.filter((tab) => canAccessPath(tab.key, menuPaths));
      return kept.length === prev.length ? prev : kept;
    });
  }, [menus]);

  useEffect(() => {
    const pathname = location.pathname;
    if (!canAccessPath(pathname, menuPaths)) return;
    setTabs((prev) => upsertTab(prev, pathname, menus));
    const symbol = stockSymbolOf(pathname);
    if (symbol) {
      // 详情页标签带上中文名，解析完成前先用代码占位。
      loadStockName(symbol).then((name) => {
        if (!name) return;
        setTabs((prev) => prev.map((tab) => (
          tab.key === pathname ? { ...tab, label: stockTabLabel(symbol, name) } : tab
        )));
      });
    }
  }, [location.pathname, menus]);

  const close = useCallback((key) => {
    setTabs((prev) => {
      const index = prev.findIndex((tab) => tab.key === key);
      if (index < 0) return prev;
      const next = prev.filter((tab) => tab.key !== key);
      if (location.pathname === key) {
        const target = next[index] || next[index - 1] || null;
        navigate(target?.key || fallbackPath);
      }
      return next;
    });
  }, [location.pathname, navigate, fallbackPath]);

  const closeCurrent = useCallback(() => {
    if (location.pathname) close(location.pathname);
  }, [close, location.pathname]);

  const closeOthers = useCallback(() => {
    setTabs((prev) => {
      const kept = prev.filter((tab) => tab.key === location.pathname);
      return kept.length ? kept : prev;
    });
  }, [location.pathname]);

  const closeAll = useCallback(() => {
    setTabs([]);
    navigate(fallbackPath);
  }, [navigate, fallbackPath]);

  return { tabs, close, closeCurrent, closeOthers, closeAll };
}

export default function TabBar({ tabs, onSelect, onClose, onCloseCurrent, onCloseOthers, onCloseAll }) {
  const location = useLocation();
  const items = tabs.map((tab) => ({
    key: tab.key,
    closable: true,
    label: (
      <Tooltip title={tab.label} mouseEnterDelay={0.6}>
        <span className="app-tab-label">{tab.label}</span>
      </Tooltip>
    ),
  }));

  const menuItems = [
    { key: "current", label: "关闭当前" },
    { key: "others", label: "关闭其他" },
    { key: "all", label: "关闭全部" },
  ];

  const onMenuClick = ({ key }) => {
    if (key === "current") onCloseCurrent();
    if (key === "others") onCloseOthers();
    if (key === "all") onCloseAll();
  };

  return (
    <div className="app-tabbar">
      <Tabs
        type="editable-card"
        size="small"
        hideAdd
        activeKey={location.pathname}
        items={items}
        onChange={onSelect}
        onEdit={(key, action) => {
          if (action === "remove") onClose(key);
        }}
        tabBarGutter={6}
        tabBarExtraContent={(
          <Dropdown menu={{ items: menuItems, onClick: onMenuClick }} trigger={["click"]}>
            <Button size="small" type="text" className="app-tabbar-more">
              <DownOutlined />
            </Button>
          </Dropdown>
        )}
      />
      {tabs.length === 0 ? (
        <Typography.Text type="secondary" className="app-tabbar-empty">
          暂无打开的页面
        </Typography.Text>
      ) : null}
    </div>
  );
}
