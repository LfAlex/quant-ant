import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api.js";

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

export default function StockLink({ symbol, name, showCode = true, className = "" }) {
  const [resolvedName, setResolvedName] = useState(name || "");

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
  return (
    <Link
      to={`/stocks/${encodeURIComponent(symbol)}`}
      className={`stock-link ${className}`}
      onClick={(event) => event.stopPropagation()}
      title={`查看 ${resolvedName || symbol} 个股行情`}
    >
      <span className="stock-link-name">{resolvedName || "名称加载中"}</span>
      {showCode ? <span className="stock-link-code">{symbol}</span> : null}
    </Link>
  );
}
