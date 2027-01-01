import { useEffect, useState } from "react";
import { Button, Modal, Select, Space, Tag, Typography } from "antd";
import {
  DEFAULT_MA_WINDOWS, MA_WINDOW_PRESETS, MAX_MA_WINDOW, MAX_MA_WINDOWS, MIN_MA_WINDOW,
  normalizeMaWindows,
} from "../maWindows.js";
import { focusModalContainer } from "../focusPopup.js";

export default function MaSettingsButton({ value = DEFAULT_MA_WINDOWS, onChange }) {
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState(value);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) {
      setDraft(value);
      setError("");
    }
  }, [open, value]);

  const confirm = () => {
    const parsed = draft.map((item) => Number(item));
    if (parsed.some((item) => !Number.isInteger(item)
      || item < MIN_MA_WINDOW || item > MAX_MA_WINDOW)) {
      setError(`均线周期需为 ${MIN_MA_WINDOW}~${MAX_MA_WINDOW} 的整数天`);
      return;
    }
    const unique = [...new Set(parsed)];
    if (!unique.length) {
      setError("请至少选择一条均线");
      return;
    }
    if (unique.length > MAX_MA_WINDOWS) {
      setError(`最多显示 ${MAX_MA_WINDOWS} 条均线`);
      return;
    }
    onChange?.(normalizeMaWindows(unique));
    setOpen(false);
  };

  return (
    <>
      <Button size="small" onClick={() => setOpen(true)}>
        均线设置（{(value || DEFAULT_MA_WINDOWS).join("/")}）
      </Button>
      <Modal
        title="均线设置"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={confirm}
        okText="应用"
        cancelText="取消"
        getContainer={focusModalContainer}
        destroyOnHidden
      >
        <Space direction="vertical" size={12} style={{ width: "100%" }}>
          <Typography.Text type="secondary">
            选择或输入均线天数，最多 {MAX_MA_WINDOWS} 条（{MIN_MA_WINDOW}~{MAX_MA_WINDOW} 天），
            设置保存在当前账号，图表与请求按所选周期显示。
          </Typography.Text>
          <Select
            mode="tags"
            style={{ width: "100%" }}
            value={draft.map(String)}
            onChange={(values) => {
              setDraft(values.map((item) => Number(item)));
              setError("");
            }}
            options={MA_WINDOW_PRESETS.map((window) => ({
              value: String(window), label: `MA${window}`,
            }))}
            tokenSeparators={[",", "，", " "]}
            placeholder={`例如 ${DEFAULT_MA_WINDOWS.join(",")}`}
            tagRender={({ value, closable, onClose }) => (
              <Tag closable={closable} onClose={onClose} style={{ marginInlineEnd: 4 }}>MA{value}</Tag>
            )}
          />
          {error ? <Typography.Text type="danger">{error}</Typography.Text> : null}
        </Space>
      </Modal>
    </>
  );
}
