import { Popover, Tag } from "antd";

const BADGE_COLORS = {
  "AI 生成": "magenta",
  "AI 生成 · 人工已改": "purple",
  "人工策略 · AI 调整": "gold",
  "含 AI 因子": "cyan",
};

// 徽标文案只认服务端 origin_badge；前端不做任何拼装，避免各页说法不一。
export function originBadgeText(item) {
  return item?.origin_badge || null;
}

function provenanceLines(item) {
  const lines = [];
  const ai = item?.ai || {};
  if (ai.campaign_name) lines.push(`项目：${ai.campaign_name}`);
  else if (ai.campaign_id != null) lines.push(`项目 #${ai.campaign_id}`);
  if (ai.trial_id != null) lines.push(`试验 #${ai.trial_id}`);
  if (ai.model) lines.push(`模型：${ai.model}`);
  if (item?.approval_by) lines.push(`审批人：${item.approval_by}`);
  if (item?.published_by) lines.push(`发布人：${item.published_by}`);
  return lines;
}

export default function OriginBadge({ item }) {
  const text = originBadgeText(item);
  if (!text) return null;
  const tag = <Tag color={BADGE_COLORS[text] || "default"}>{text}</Tag>;
  const lines = provenanceLines(item);
  if (lines.length === 0) return tag;
  return (
    <Popover
      title="来源溯源"
      content={
        <div>
          {lines.map((line) => (
            <div key={line}>{line}</div>
          ))}
        </div>
      }
    >
      <span style={{ cursor: "pointer" }}>{tag}</span>
    </Popover>
  );
}
