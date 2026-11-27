import { useEffect, useRef, useState } from "react";
import dayjs from "dayjs";
import { message } from "antd";
import { api, errorText } from "../api.js";

export default function useLatestTradeDate(preferredDate) {
  const preferred = preferredDate && dayjs(preferredDate).isValid()
    ? dayjs(preferredDate)
    : null;
  const [tradeDate, setTradeDateState] = useState(preferred);
  const [error, setError] = useState(null);
  const userSelected = useRef(Boolean(preferred));

  const setTradeDate = (value) => {
    userSelected.current = true;
    setTradeDateState(value);
  };

  useEffect(() => {
    if (preferred) return undefined;
    let cancelled = false;
    api.get("/api/calendar/latest-trade-date")
      .then((payload) => {
        if (cancelled || userSelected.current) return;
        const latest = dayjs(payload?.trade_date);
        if (!latest.isValid()) throw new Error("交易日历返回了无效日期");
        setTradeDateState(latest);
        setError(null);
      })
      .catch((requestError) => {
        if (cancelled) return;
        const text = errorText(requestError);
        setError(text);
        message.error(`加载最近交易日失败：${text}`);
      });
    return () => {
      cancelled = true;
    };
    // 首选日期只参与首次初始化，后续以用户显式选择为准。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return { tradeDate, setTradeDate, error };
}
