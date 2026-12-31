import { useLayoutEffect, useMemo, useRef, useState } from "react";
import EChart from "./EChart.jsx";
import { buildIntradayPreviewOption } from "./intraday.js";

const CARD_WIDTH = 340;
const CARD_MARGIN = 8;
const CARD_GAP = 16;

function periodLabel(period) {
  if (!period) return null;
  return `${period} 分钟`;
}

export default function HoverIntradayCard({ date, anchorX, payload, loading, error }) {
  const cardRef = useRef(null);
  const [left, setLeft] = useState(CARD_MARGIN);

  useLayoutEffect(() => {
    const card = cardRef.current;
    const host = card?.parentElement;
    const width = card?.offsetWidth || CARD_WIDTH;
    const hostWidth = host?.clientWidth || 0;
    const x = Number(anchorX);
    if (!Number.isFinite(x) || hostWidth <= 0) {
      setLeft(CARD_MARGIN);
      return;
    }
    const preferred = x + CARD_GAP;
    const adjacent = preferred + width <= hostWidth - CARD_MARGIN ? preferred : x - width - CARD_GAP;
    setLeft(Math.max(CARD_MARGIN, Math.min(adjacent, hostWidth - width - CARD_MARGIN)));
  }, [anchorX]);

  const points = payload?.points || [];
  const option = useMemo(
    () => buildIntradayPreviewOption(points, payload?.previous_close),
    [points, payload?.previous_close]
  );

  return (
    <div
      ref={cardRef}
      className="hover-intraday-card"
      data-testid="hover-intraday"
      style={{ left, width: CARD_WIDTH }}
    >
      <div className="hover-intraday-head">
        <span>{date} 分时</span>
        {periodLabel(payload?.period) ? (
          <span className="hover-intraday-period">{periodLabel(payload?.period)}</span>
        ) : null}
      </div>
      <div className="hover-intraday-body">
        {loading ? <div className="hover-intraday-empty">分时加载中…</div> : null}
        {!loading && error ? (
          <div className="hover-intraday-empty">分时加载失败：{error}</div>
        ) : null}
        {!loading && !error && !points.length ? (
          <div className="hover-intraday-empty">该日无分钟数据</div>
        ) : null}
        {!loading && !error && points.length ? <EChart option={option} height={150} /> : null}
      </div>
    </div>
  );
}
