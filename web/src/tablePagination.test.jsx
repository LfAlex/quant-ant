// @vitest-environment jsdom
import { describe, expect, it, beforeEach, afterEach, vi } from "vitest";
import { fireEvent, render, cleanup, waitFor } from "@testing-library/react";
import { Table } from "antd";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

/**
 * 全站分页守卫：antd Table 的 pageSize 是受控属性，外部固定值会让
 * 「每页条数」切换后立刻回弹（点击没反应）。统一使用非受控的 defaultPageSize。
 *
 * 本文件同时用真实 antd Table 复现该行为，避免后续有人改回受控写法。
 */

const SRC_DIR = path.dirname(fileURLToPath(import.meta.url));

function sourceFiles(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(full);
    if (!/\.(jsx?|tsx?)$/.test(entry.name) || entry.name.includes(".test.")) return [];
    return [full];
  });
}

function walkPaginationBlocks(source) {
  // 每个 pagination={{ ... }} 配置块；模板串 ${total} 不含连续 }}，不会截断
  return source.split("pagination={{").slice(1).map((chunk) => chunk.split("}}")[0]);
}

beforeEach(() => {
  window.matchMedia = vi.fn(() => ({
    matches: false,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
  window.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
});

afterEach(cleanup);

describe("全站 Table 分页使用非受控 defaultPageSize", () => {
  const files = sourceFiles(SRC_DIR);

  it("扫描到多个页面文件，且覆盖当前全部 21 处分页配置", () => {
    expect(files.length).toBeGreaterThan(10);
    const blocks = files.flatMap((f) => walkPaginationBlocks(fs.readFileSync(f, "utf8")));
    // 下界断言：新增分页不会硬失败，但仍会被下面两项守卫逐一检查
    expect(blocks.length).toBeGreaterThanOrEqual(21);
  });

  it("没有任何分页使用受控 pageSize（会覆盖内部切换结果）", () => {
    for (const file of files) {
      const source = fs.readFileSync(file, "utf8");
      for (const block of walkPaginationBlocks(source)) {
        // defaultPageSize / pageSizeOptions 不含「独立的 pageSize:」，不会误伤
        expect(block, `${path.relative(SRC_DIR, file)} 存在受控 pageSize`).not.toMatch(/(^|\s)pageSize\s*:/);
      }
    }
  });

  it("每处分页都声明了 defaultPageSize；带切换器的四个榜单均可改变每页条数", () => {
    let withChanger = 0;
    for (const file of files) {
      for (const block of walkPaginationBlocks(fs.readFileSync(file, "utf8"))) {
        expect(block, path.relative(SRC_DIR, file)).toMatch(/defaultPageSize\s*:\s*\d+/);
        if (/showSizeChanger\s*:\s*true/.test(block)) {
          withChanger += 1;
          expect(block).toMatch(/pageSizeOptions\s*:/);
        }
      }
    }
    // ReplayPage：涨停池 / 炸板池 / 席位净买榜 / 上榜个股
    expect(withChanger).toBe(4);
  });
});

describe("antd Table 每页条数切换行为", () => {
  const columns = [{ title: "名称", dataIndex: "name" }];
  const data = Array.from({ length: 60 }, (_, i) => ({ key: i, name: `股票 ${i}` }));
  const options = [10, 20, 50];

  const rowCount = (container) => container.querySelectorAll("tbody tr.ant-table-row").length;

  // rc-select 的 size changer 下拉挂在 body 的 portal 上，打开有异步延迟；
  // 测试环境未挂中文 locale，选项文案为 "20 / page"（线上为中文 "20 条/页"）。
  async function pickPageSize(container, size) {
    const selector = container.querySelector(".ant-pagination-options .ant-select-selector");
    expect(selector, "存在每页条数切换器").toBeTruthy();
    fireEvent.mouseDown(selector);
    await waitFor(() => {
      expect(document.querySelectorAll(".ant-select-item-option").length).toBeGreaterThan(0);
    });
    const pattern = new RegExp(`^${size}\\s*(?:/\\s*page|条\\s*/\\s*页)$`, "i");
    const option = Array.from(document.querySelectorAll(".ant-select-item-option"))
      .find((el) => pattern.test((el.getAttribute("title") || el.textContent).trim()));
    expect(option, `存在 ${size} 条/页 选项`).toBeTruthy();
    fireEvent.click(option);
  }

  it("受控 pageSize 会让切换回弹（根因复现）", async () => {
    const { container } = render(
      <Table
        columns={columns}
        dataSource={data}
        pagination={{ pageSize: 10, showSizeChanger: true, pageSizeOptions: options }}
      />
    );
    expect(rowCount(container)).toBe(10);
    await pickPageSize(container, 20);
    expect(rowCount(container)).toBe(10); // 立刻回弹 -> 点击没反应
  });

  it("defaultPageSize 下点击 20 条/页立即生效", async () => {
    const { container } = render(
      <Table
        columns={columns}
        dataSource={data}
        pagination={{ defaultPageSize: 10, showSizeChanger: true, pageSizeOptions: options }}
      />
    );
    expect(rowCount(container)).toBe(10);
    await pickPageSize(container, 20);
    expect(rowCount(container)).toBe(20);
  });
});
