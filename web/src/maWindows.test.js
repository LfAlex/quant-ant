import { describe, expect, it } from "vitest";
import {
  DEFAULT_MA_WINDOWS, MA_WINDOW_PRESETS, normalizeMaWindows,
} from "./maWindows.js";

describe("maWindows", () => {
  it("提供 40/80/160 长周期均线预设", () => {
    expect(MA_WINDOW_PRESETS).toEqual(expect.arrayContaining([40, 80, 160]));
  });

  it("默认均线保持 5/10/20/60", () => {
    expect(DEFAULT_MA_WINDOWS).toEqual([5, 10, 20, 60]);
  });

  it("归一化去重排序并丢弃非法值", () => {
    expect(normalizeMaWindows([160, "40", 40, 0, 251, 3.5, 80])).toEqual([40, 80, 160]);
  });

  it("空输入回退默认值", () => {
    expect(normalizeMaWindows([])).toEqual(DEFAULT_MA_WINDOWS);
    expect(normalizeMaWindows(null)).toEqual(DEFAULT_MA_WINDOWS);
  });
});
