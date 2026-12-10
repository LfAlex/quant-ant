import { useEffect, useMemo, useState } from "react";
import { AutoComplete, Button, Input, Space, Tag, Typography } from "antd";
import { api } from "../api.js";

export default function StockSearch({
  onSelect,
  onAdd,
  addLabel = "加自选",
  placeholder = "搜索代码 / 中文名 / 别名",
  width = 360,
  clearOnSelect = false,
}) {
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState([]);
  const [adding, setAdding] = useState("");

  useEffect(() => {
    const text = query.trim();
    if (!text) {
      setHits([]);
      return undefined;
    }
    let cancelled = false;
    const timer = setTimeout(() => {
      api
        .get("/api/symbols/search", { q: text, limit: 20 })
        .then((rows) => {
          if (!cancelled) {
            setHits(rows || []);
        }
        })
        .catch(() => {
          if (!cancelled) {
            setHits([]);
          }
        });
    }, 250);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [query]);

  const options = useMemo(
    () =>
      hits.map((hit) => ({
        value: hit.symbol,
        label: (
          <div className="stock-search-option">
            <Space size={6}>
              <Typography.Text strong>{hit.name}</Typography.Text>
              <Typography.Text>{hit.symbol}</Typography.Text>
              <Tag>{hit.board || "—"}</Tag>
            </Space>
            {onAdd ? (
              <Button
                size="small"
                loading={adding === hit.symbol}
                onClick={async (event) => {
                  event.preventDefault();
                  event.stopPropagation();
                  setAdding(hit.symbol);
                  try {
                    await onAdd(hit);
                    setQuery("");
                    setHits([]);
                  } catch {
                    // 父组件展示错误；保留搜索结果便于用户修正后重试。
                  } finally {
                    setAdding("");
                  }
                }}
              >
                {addLabel}
              </Button>
            ) : null}
          </div>
        ),
      })),
    [hits, onAdd, addLabel, adding]
  );

  return (
    <AutoComplete
      value={query}
      options={options}
      onChange={setQuery}
      onSelect={(symbol) => {
        const hit = hits.find((item) => item.symbol === symbol);
        if (hit) {
          if (clearOnSelect) {
            setQuery("");
            setHits([]);
          }
          onSelect?.(hit);
        }
      }}
      style={{ width }}
      popupMatchSelectWidth={520}
    >
      <Input.Search allowClear placeholder={placeholder} />
    </AutoComplete>
  );
}
