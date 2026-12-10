import { useEffect, useMemo, useState } from "react";
import {
  Alert, Button, Card, Col, Empty, Row, Space, Spin, Table, Tabs, Tag, Typography,
} from "antd";
import { api, errorText } from "../api.js";
import EChart from "./EChart.jsx";
import StockKLineChart from "./StockKLineChart.jsx";
import { buildIntradayOption } from "./intraday.js";
import {
  SeatScaleBar, buildTraderSeatBoards, DRAWER_SEAT_COLUMNS, SELL_SEAT_COLUMNS,
  BUY_AMOUNT_COLOR, SELL_AMOUNT_COLOR,
  REASON_SCOPE_COLORS, DAY_K_INDICATORS, money, signColor,
} from "./lhbShared.jsx";

// 默认展示最近一次上榜；指定日期（如复盘页当前交易日）存在时优先展示它。
export function pickLhbDate(dates = [], initialDate = null) {
  if (!dates.length) return null;
  return initialDate && dates.includes(initialDate) ? initialDate : dates[0];
}

// 同日多榜时按上榜原因切换；未选中或原因不在列表时回退第一张。
export function pickLhbBoard(boards = [], reason = null) {
  return boards.find((item) => item.reason === reason) || boards[0] || null;
}

/**
 * 个股龙虎榜历史面板：日期行 Tab + 每次上榜的口径/原因/席位买卖双表。
 * compact=true 时省略分时与日 K（个股详情页已有行情图表，只展示上榜信息）。
 */
export default function StockLhbBoard({ symbol, name, initialDate = null, compact = false }) {
  const [payload, setPayload] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [selectedDate, setSelectedDate] = useState(null);
  const [selectedBoardReason, setSelectedBoardReason] = useState(null);
  const [selectedSeatName, setSelectedSeatName] = useState(null);
  const [minutePayload, setMinutePayload] = useState(null);
  const [minuteLoading, setMinuteLoading] = useState(false);
  const [minuteError, setMinuteError] = useState(null);

  useEffect(() => {
    if (!symbol) return undefined;
    let cancelled = false;
    setLoading(true);
    setError(null);
    setPayload(null);
    setSelectedDate(null);
    setSelectedSeatName(null);
    api.get(`/api/stocks/${encodeURIComponent(symbol)}/lhb-history`, { limit: 20 })
      .then((data) => {
        if (cancelled) return;
        setPayload(data);
        setSelectedDate(pickLhbDate(data?.dates || [], initialDate));
      })
      .catch((err) => {
        if (!cancelled) setError(errorText(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [symbol, initialDate]);

  const dates = payload?.dates || [];
  const items = payload?.items || [];
  const current = useMemo(
    () => items.find((item) => item.trade_date === selectedDate) || null,
    [items, selectedDate],
  );
  // 同一交易日可能命中多张榜（日换手 / 连续三日累计等），按上榜原因切换；
  // 老接口没有 boards 时退化为单榜。
  const boards = useMemo(() => {
    if (!current) return [];
    return Array.isArray(current.boards) && current.boards.length
      ? current.boards
      : [current];
  }, [current]);
  const board = useMemo(
    () => pickLhbBoard(boards, selectedBoardReason),
    [boards, selectedBoardReason],
  );
  const { buyRows, sellRows } = useMemo(
    () => buildTraderSeatBoards(board?.rows || []),
    [board],
  );
  const rowScope = board?.reason_scope || current?.reason_scope || null;

  useEffect(() => {
    setSelectedSeatName(null);
  }, [selectedDate, selectedBoardReason, symbol]);

  useEffect(() => {
    setSelectedBoardReason(null);
  }, [selectedDate]);

  useEffect(() => {
    if (compact || !symbol || !selectedDate) return undefined;
    let cancelled = false;
    setMinuteLoading(true);
    setMinuteError(null);
    setMinutePayload(null);
    api.get(`/api/stocks/${encodeURIComponent(symbol)}/kline`, {
      period: "1", adjust: "raw", start: selectedDate, end: selectedDate, limit: 500,
    })
      .then((data) => {
        if (!cancelled) setMinutePayload(data);
      })
      .catch((err) => {
        if (!cancelled) setMinuteError(errorText(err));
      })
      .finally(() => {
        if (!cancelled) setMinuteLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [symbol, selectedDate, compact]);

  const minuteOption = useMemo(() => {
    const points = (minutePayload?.bars || []).map((bar) => ({
      ...bar,
      time: String(bar.datetime || "").slice(11, 16),
    }));
    return points.length ? buildIntradayOption(points, null) : null;
  }, [minutePayload]);
  const totalMinuteAmount = useMemo(
    () => (minutePayload?.bars || []).reduce((sum, bar) => sum + (Number(bar.amount) || 0), 0),
    [minutePayload],
  );
  const selectedSeat = useMemo(
    () => [...buyRows, ...sellRows].find((item) => item.seat_name === selectedSeatName) || null,
    [buyRows, sellRows, selectedSeatName],
  );

  if (loading && !payload) {
    return <Spin style={{ display: "block", padding: 48, textAlign: "center" }} tip="加载龙虎榜历史…" />;
  }
  if (error) {
    return <Alert type="error" showIcon message={`龙虎榜历史加载失败：${error}`} />;
  }
  if (!payload || payload.empty || !dates.length || !current) {
    return <Empty description="该股暂无龙虎榜上榜记录" />;
  }

  const seatTable = (title, rows, columns) => (
    <Card title={`${title} · ${rows.length} 个`} size="small">
      <Table
        size="small"
        rowKey="seat_name"
        dataSource={rows}
        columns={columns}
        pagination={false}
        onRow={(record) => ({
          onClick: () => setSelectedSeatName(record.seat_name),
          style: { cursor: "pointer" },
        })}
        rowClassName={(record) => (record.seat_name === selectedSeatName ? "seat-row-selected" : "")}
        scroll={{ x: 720 }}
        locale={{ emptyText: <Empty description={`暂无${title}席位`} /> }}
      />
    </Card>
  );

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      <div className="lhb-date-tabs">
        {dates.map((day) => (
          <Button
            key={day}
            size="small"
            type={day === selectedDate ? "primary" : "default"}
            onClick={() => setSelectedDate(day)}
          >
            {day}
          </Button>
        ))}
        <Typography.Text type="secondary">共 {dates.length} 个上榜日 · 默认最近一次</Typography.Text>
      </div>

      {boards.length > 1 ? (
        <div className="lhb-date-tabs">
          <Typography.Text type="secondary">上榜原因</Typography.Text>
          {boards.map((item) => (
            <Button
              key={item.reason || "unknown"}
              size="small"
              type={item.reason === (board?.reason ?? null) ? "primary" : "default"}
              onClick={() => setSelectedBoardReason(item.reason)}
            >
              {item.reason || "未提供上榜原因"}
            </Button>
          ))}
        </div>
      ) : null}

      <Alert
        type="info"
        showIcon
        message={(
          <Space size={10} wrap>
            <Typography.Text strong>{current.trade_date} 上榜</Typography.Text>
            <Tag color={REASON_SCOPE_COLORS[rowScope] || "default"}>
              {rowScope || "-"}
            </Tag>
            <span>
              买入 <b style={{ color: BUY_AMOUNT_COLOR }}>{money(board?.buy_amount)}</b>
            </span>
            <span>
              卖出 <b style={{ color: SELL_AMOUNT_COLOR }}>{money(board?.sell_amount)}</b>
            </span>
            <span>
              净额 <Typography.Text type={signColor(board?.net_amount)}>
                <b>{money(board?.net_amount)}</b>
              </Typography.Text>
            </span>
          </Space>
        )}
        description={board?.reason || "未提供上榜原因"}
      />

      {compact ? (
        <SeatScaleBar seat={selectedSeat} totalAmount={0} />
      ) : (
        <Card title="当日行情" size="small">
          <Tabs
            items={[
              {
                key: "intraday",
                label: "当日分时",
                children: (
                  <Space direction="vertical" size={12} style={{ width: "100%" }}>
                    <SeatScaleBar seat={selectedSeat} totalAmount={totalMinuteAmount} />
                    {minuteError ? (
                      <Alert type="warning" showIcon message={`分时数据不可用：${minuteError}`} />
                    ) : minuteOption ? (
                      <EChart option={minuteOption} height={340} />
                    ) : (
                      <Empty description={minuteLoading ? "分时加载中" : "当日暂无分钟数据"} />
                    )}
                  </Space>
                ),
              },
              {
                key: "day",
                label: "日 K",
                children: (
                  <StockKLineChart
                    key={`${symbol}-${current.trade_date}`}
                    symbol={symbol}
                    period="day"
                    end={current.trade_date}
                    realtime={false}
                    indicators={DAY_K_INDICATORS}
                  />
                ),
              },
            ]}
          />
        </Card>
      )}

      <Row gutter={16}>
        <Col xs={24} xl={12}>
          {seatTable("买入席位", buyRows, DRAWER_SEAT_COLUMNS)}
        </Col>
        <Col xs={24} xl={12}>
          {seatTable("卖出席位", sellRows, SELL_SEAT_COLUMNS)}
        </Col>
      </Row>
      <Typography.Text type="secondary">
        {name ? `${name} · ` : ""}席位标签依据公开资料的市场共识整理，非交易所官方认定；龙虎榜不含成交时点与价位。
      </Typography.Text>
    </Space>
  );
}
