import { describe, expect, it } from "vitest";
import { bodyWithoutTitle, socialImageUrl } from "./SocialPostList.jsx";

describe("社区帖子展示辅助", () => {
  it("去掉正文开头重复的标题与股票标签", () => {
    expect(
      bodyWithoutTitle("$华东重机(002685)$\n 11月27日复盘记录\n期待已久的大涨", "11月27日复盘记录")
    ).toBe("期待已久的大涨");
    expect(
      bodyWithoutTitle("$华东重机(002685)$ 今日操作：梭哈华东重机。\n今日收益率：-3%", "今日操作：梭哈华东重机。")
    ).toBe("今日收益率：-3%");
    expect(bodyWithoutTitle("正文第一行\n正文第二行", "另一个标题")).toBe("正文第一行\n正文第二行");
  });

  it("淘股吧图片取站内派生尺寸，其它站原样返回", () => {
    const base = "https://image.tgb.cn/img/2026/11/26/a.jpg";
    expect(socialImageUrl(base, "760w")).toBe(`${base}_760w.png`);
    expect(socialImageUrl(base, "max")).toBe(`${base}_max.png`);
    expect(socialImageUrl(`${base}_max.png`, "max")).toBe(`${base}_max.png`);
    expect(socialImageUrl("https://i.thsi.cn/img/a.jpg", "max")).toBe("https://i.thsi.cn/img/a.jpg");
  });
});
