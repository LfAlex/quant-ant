import { Alert, Space, Tag, Tooltip, Typography } from "antd";

// 龙虎榜下钻的共享展示口径：复盘页、个股下钻弹窗、个股详情页龙虎榜按钮共用，
// 避免三处各自定义席位标签 / 口径判定 / 金额格式而出现不一致。

export function money(value) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) {
    return "-";
  }
  const abs = Math.abs(Number(value));
  if (abs >= 1e12) {
    return `${(Number(value) / 1e12).toFixed(2)} 万亿`;
  }
  return `${(Number(value) / 1e8).toFixed(2)} 亿`;
}

export function signColor(value) {
  return Number(value) >= 0 ? "success" : "danger";
}

// 买卖金额固定着色：买入红、卖出绿，与全站红涨绿跌一致，不随正负变化。
export const BUY_AMOUNT_COLOR = "#d9363e";
export const SELL_AMOUNT_COLOR = "#159a75";

export function amountText(value, color) {
  return <span style={{ color }}>{money(value)}</span>;
}

export const SEAT_COLORS = { 机构: "blue", 北向: "geekblue", 游资: "orange" };
// 席位标签（游资名 / 机构 / 北上资金 / 散户 / 量化）按类型着色，独立于三类聚合口径
export const SEAT_TAG_COLORS = {
  hot_money: "orange", institution: "blue", northbound: "geekblue",
  retail: "gold", quant: "cyan", general: "default",
};
export const SEAT_TAG_COLUMN = {
  title: "标签",
  dataIndex: "seat_tag",
  width: 100,
  render: (value, record) => (value
    ? <Tag color={SEAT_TAG_COLORS[record.seat_tag_type] || "default"}>{value}</Tag>
    : "-"),
};

// 龙虎榜口径：与后端 quant/market_review.reason_scope 保持同一套关键词。
// 「连续三个交易日…累计」「严重异常期间…累计」披露的是区间合计金额，
// 不能与当日分时 / 当日成交额直接对应。
export function reasonScope(reason) {
  return /累计|连续|异常期间/.test(String(reason || "")) ? "多日累计" : "单日";
}

export function mergeScopes(scopes = []) {
  const unique = new Set((scopes || []).filter(Boolean));
  if (!unique.size || (unique.size === 1 && unique.has("单日"))) return "单日";
  if (unique.size === 1 && unique.has("多日累计")) return "多日累计";
  return "混合";
}

// 席位金额量级：占比仅为「买卖合计 ÷ 当日分钟成交额」的量级参照，
// 不代表席位实际成交时点；多日累计榜金额为区间合计，占比不适用。
export function seatScale(seat, totalAmount) {
  const buy = Number(seat?.buy_amount) || 0;
  const sell = Number(seat?.sell_amount) || 0;
  const net = Number(seat?.net_amount) || 0;
  const total = Number(totalAmount) || 0;
  const cumulative = Boolean(seat?.reason_scope) && seat.reason_scope !== "单日";
  return {
    buy,
    sell,
    net,
    turnover: buy + sell,
    share: !cumulative && total > 0 ? Math.round(((buy + sell) / total) * 1000) / 10 : null,
    cumulative,
  };
}

export const REASON_SCOPE_COLORS = { 单日: "blue", 多日累计: "orange", 混合: "gold" };
export const REASON_SCOPE_COLUMN = {
  title: "口径",
  dataIndex: "reason_scope",
  width: 95,
  render: (value) => <Tag color={REASON_SCOPE_COLORS[value] || "default"}>{value || "-"}</Tag>,
};

// 个股下钻：按席位合并原始流水，买入/卖出各自成榜；同一席位双边金额都保留
export function buildTraderSeatBoards(rows = []) {
  const seats = new Map();
  for (const row of rows || []) {
    const name = row?.seat_name || "-";
    let seat = seats.get(name);
    if (!seat) {
      seat = {
        seat_name: name,
        category: row?.category || "",
        seat_tag: row?.seat_tag || "",
        seat_tag_type: row?.seat_tag_type || "",
        buy_amount: 0,
        sell_amount: 0,
        net_amount: 0,
        scopes: [],
      };
      seats.set(name, seat);
    }
    const buy = Number(row?.buy_amount) || 0;
    const sell = Number(row?.sell_amount) || 0;
    const net = Number(row?.net_amount);
    seat.buy_amount += buy;
    seat.sell_amount += sell;
    seat.net_amount += Number.isFinite(net) ? net : buy - sell;
    seat.scopes.push(row?.reason_scope || reasonScope(row?.reason));
  }
  const all = Array.from(seats.values());
  for (const seat of all) {
    seat.reason_scope = mergeScopes(seat.scopes);
    delete seat.scopes;
  }
  return {
    buyRows: all.filter((item) => item.buy_amount > 0).sort((a, b) => b.buy_amount - a.buy_amount),
    sellRows: all.filter((item) => item.sell_amount > 0).sort((a, b) => b.sell_amount - a.sell_amount),
  };
}

// 个股下钻席位表：买入席位以买入额为主列，卖出席位以卖出额为主列，
// 两侧的买卖金额列只交换顺序，字段口径完全一致。
const SEAT_INFO_COLUMNS = [
  {
    title: "席位",
    dataIndex: "seat_name",
    width: 170,
    ellipsis: true,
    // 名称过长时按列宽截断，悬停显示全称
    render: (value) => (value ? <Tooltip title={value}><span>{value}</span></Tooltip> : "-"),
  },
  {
    title: "类型",
    dataIndex: "category",
    width: 70,
    render: (value) => <Tag color={SEAT_COLORS[value] || "default"}>{value || "-"}</Tag>,
  },
  SEAT_TAG_COLUMN,
  REASON_SCOPE_COLUMN,
];
const BUY_AMOUNT_COLUMN = {
  title: "买入",
  dataIndex: "buy_amount",
  width: 95,
  render: (value) => amountText(value, BUY_AMOUNT_COLOR),
};
const SELL_AMOUNT_COLUMN = {
  title: "卖出",
  dataIndex: "sell_amount",
  width: 95,
  render: (value) => amountText(value, SELL_AMOUNT_COLOR),
};
const NET_AMOUNT_COLUMN = {
  title: "净买额",
  dataIndex: "net_amount",
  width: 95,
  render: (value) => (
    <Typography.Text type={signColor(value)}>{money(value)}</Typography.Text>
  ),
};

export const DRAWER_SEAT_COLUMNS = [
  ...SEAT_INFO_COLUMNS,
  BUY_AMOUNT_COLUMN,
  SELL_AMOUNT_COLUMN,
  NET_AMOUNT_COLUMN,
];

export const SELL_SEAT_COLUMNS = [
  ...SEAT_INFO_COLUMNS,
  SELL_AMOUNT_COLUMN,
  BUY_AMOUNT_COLUMN,
  NET_AMOUNT_COLUMN,
];

// 用模块级常量保持引用稳定，避免每次渲染都重建图表指标
export const DAY_K_INDICATORS = {
  ma: true, boll: false, volume: true, macd: true, kdj: false, rsi: false,
};

export function SeatScaleBar({ seat, totalAmount }) {
  if (!seat) {
    return (
      <Alert
        type="info"
        showIcon
        message="点击下方任意席位，查看其当日金额量级"
        description="龙虎榜只披露席位当日买入 / 卖出 / 净额汇总，不含成交时间与价位；分时图不标注席位买卖点，此处占比仅为量级参照。"
      />
    );
  }
  const scale = seatScale(seat, totalAmount);
  return (
    <Alert
      type={scale.cumulative ? "warning" : "info"}
      showIcon
      message={(
        <Space size={8} wrap>
          <Typography.Text strong>{seat.seat_name}</Typography.Text>
          {seat.seat_tag
            ? <Tag color={SEAT_TAG_COLORS[seat.seat_tag_type] || "default"}>{seat.seat_tag}</Tag>
            : null}
          <Tag color={REASON_SCOPE_COLORS[seat.reason_scope] || "default"}>{seat.reason_scope || "-"}</Tag>
        </Space>
      )}
      description={(
        <Space direction="vertical" size={2}>
          <Space size={16} wrap>
            <span>
              买入 <b style={{ color: BUY_AMOUNT_COLOR }}>{money(scale.buy)}</b>
            </span>
            <span>
              卖出 <b style={{ color: SELL_AMOUNT_COLOR }}>{money(scale.sell)}</b>
            </span>
            <span>
              净额 <Typography.Text type={signColor(scale.net)}><b>{money(scale.net)}</b></Typography.Text>
            </span>
            <span>买卖合计 <b>{money(scale.turnover)}</b></span>
            {scale.share !== null ? <span>占当日成交额 <b>{scale.share}%</b></span> : null}
          </Space>
          <Typography.Text type="secondary">
            {scale.cumulative
              ? "该席位涉及多日累计榜，金额为区间合计，无法与当日成交额 / 分时对应，占比不适用。"
              : "占比 = 席位买卖合计 ÷ 当日分钟成交额合计，仅表示量级；龙虎榜不含成交时点与价位，分时图不标注席位买卖点。"}
          </Typography.Text>
        </Space>
      )}
    />
  );
}
