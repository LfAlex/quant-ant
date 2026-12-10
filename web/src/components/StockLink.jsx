import { useContext, useEffect, useState } from "react";
import { Link, useInRouterContext } from "react-router-dom";
import { api } from "../api.js";
import { StockDrawerContext } from "./stockDrawerContext.js";

const nameCache = new Map();

function loadName(symbol) {
  if (!nameCache.has(symbol)) {
    nameCache.set(
      symbol,
      api
        .get("/api/symbols/search", { q: symbol, limit: 10 })
        .then((rows) => (rows || []).find((row) => row.symbol === symbol)?.name || "")
        .catch(() => "")
    );
  }
  return nameCache.get(symbol);
}

// 全站个股名称入口：有全局 Drawer Provider 时点击弹出 K 线下钻窗口
// （窗口右上角「查看详情」再跳个股详情页）；无 Provider 时降级为原来的 Link，
// 保证单测独立渲染与浏览器 cmd/ctrl+click 新开详情页仍然可用。
export default function StockLink({
  symbol,
  name,
  showCode = true,
  className = "",
  initialTab = "day",
  lhbDate = null,
}) {
  const [resolvedName, setResolvedName] = useState(name || "");
  const drawer = useContext(StockDrawerContext);
  const inRouter = useInRouterContext();

  useEffect(() => {
    let cancelled = false;
    setResolvedName(name || "");
    if (!name && symbol) {
      loadName(symbol).then((value) => {
        if (!cancelled) {
          setResolvedName(value);
        }
      });
    }
    return () => {
      cancelled = true;
    };
  }, [symbol, name]);

  if (!symbol) {
    return <span>—</span>;
  }
  const label = resolvedName || "名称加载中";
  const code = showCode ? <span className="stock-link-code">{symbol}</span> : null;

  if (drawer?.openStockDrawer) {
    return (
      <a
        href={`/stocks/${encodeURIComponent(symbol)}`}
        className={`stock-link ${className}`}
        onClick={(event) => {
          event.stopPropagation();
          event.preventDefault();
          drawer.openStockDrawer({
            symbol,
            name: resolvedName || name || "",
            initialTab,
            lhbDate,
          });
        }}
        title={`查看 ${label} K 线与龙虎榜（新标签打开可进个股详情）`}
      >
        <span className="stock-link-name">{label}</span>
        {code}
      </a>
    );
  }
  const detailPath = `/stocks/${encodeURIComponent(symbol)}`;
  const children = (
    <>
      <span className="stock-link-name">{label}</span>
      {code}
    </>
  );
  const sharedProps = {
    className: `stock-link ${className}`,
    onClick: (event) => event.stopPropagation(),
    title: `查看 ${resolvedName || symbol} 个股行情`,
  };
  if (inRouter) {
    return <Link to={detailPath} {...sharedProps}>{children}</Link>;
  }
  // 无 Router（单测独立渲染列定义）时退化为普通链接，不抛 useLocation 异常
  return <a href={detailPath} {...sharedProps}>{children}</a>;
}
