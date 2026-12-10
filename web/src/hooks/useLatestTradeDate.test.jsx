// @vitest-environment jsdom
import { describe, expect, it, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { api } from "../api.js";
import useLatestTradeDate from "./useLatestTradeDate.js";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(() => Promise.resolve({ trade_date: "2026-11-27" })) },
  errorText: (error) => error?.message || String(error),
}));

describe("useLatestTradeDate", () => {
  it("默认取日历最近开市日", async () => {
    api.get.mockClear();
    const { result } = renderHook(() => useLatestTradeDate());
    await waitFor(() => expect(result.current.tradeDate).toBeTruthy());
    expect(api.get).toHaveBeenCalledWith("/api/calendar/latest-trade-date");
    expect(result.current.tradeDate.format("YYYY-MM-DD")).toBe("2026-11-27");
  });

  it("dataOnly 取最近有数据的交易日", async () => {
    api.get.mockClear();
    const { result } = renderHook(() => useLatestTradeDate(undefined, { dataOnly: true }));
    await waitFor(() => expect(result.current.tradeDate).toBeTruthy());
    expect(api.get).toHaveBeenCalledWith("/api/calendar/latest-data-date");
  });

  it("URL 指定日期时不请求默认日期", async () => {
    api.get.mockClear();
    const { result } = renderHook(() => useLatestTradeDate("2026-11-20", { dataOnly: true }));
    expect(result.current.tradeDate.format("YYYY-MM-DD")).toBe("2026-11-20");
    expect(api.get).not.toHaveBeenCalled();
  });
});
