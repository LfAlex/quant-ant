import { describe, expect, it } from "vitest";
import {
  REPLAY_CACHE_LIMIT,
  cachedReplay,
  clearReplayCache,
  rememberInFlight,
  rememberReplay,
  replayCacheSize,
  replayInFlight,
} from "./replayCache.js";

describe("复盘归因前端结果缓存", () => {
  it("按交易日缓存并在再次读取时命中", () => {
    clearReplayCache();
    const payload = { "limit-up": { summary: { limit_up: 40 } } };
    rememberReplay("2026-11-27", payload);
    expect(cachedReplay("2026-11-27")).toBe(payload);
    expect(cachedReplay("2026-11-26")).toBeNull();
    expect(replayCacheSize()).toBe(1);
  });

  it("超过容量上限时淘汰最早写入的交易日", () => {
    clearReplayCache();
    for (let index = 0; index < REPLAY_CACHE_LIMIT + 4; index += 1) {
      rememberReplay(`2026-11-${String(index + 1).padStart(2, "0")}`, { index });
    }
    expect(replayCacheSize()).toBe(REPLAY_CACHE_LIMIT);
    expect(cachedReplay("2026-11-01")).toBeNull();
    expect(cachedReplay(`2026-11-${REPLAY_CACHE_LIMIT + 4}`)).toEqual({
      index: REPLAY_CACHE_LIMIT + 3,
    });
  });

  it("同一交易日的并发请求共用同一个 in-flight promise", async () => {
    clearReplayCache();
    const first = rememberInFlight("2026-11-27", Promise.resolve(["a"]));
    const second = rememberInFlight("2026-11-27", Promise.resolve(["b"]));
    expect(replayInFlight("2026-11-27")).toBe(first);
    expect(second).toBe(first);
    expect(await first).toEqual(["a"]);
    await first;
    expect(replayInFlight("2026-11-27")).toBeNull();
  });

  it("只清除指定交易日，不影响其它缓存", () => {
    clearReplayCache();
    rememberReplay("2026-11-27", { a: 1 });
    rememberReplay("2026-11-26", { b: 2 });
    clearReplayCache("2026-11-27");
    expect(cachedReplay("2026-11-27")).toBeNull();
    expect(cachedReplay("2026-11-26")).toEqual({ b: 2 });
  });
});
