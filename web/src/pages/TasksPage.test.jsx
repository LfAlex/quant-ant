// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api.js";
import TasksPage from "./TasksPage.jsx";

vi.mock("../api.js", () => ({
  api: { get: vi.fn(), post: vi.fn(), del: vi.fn() },
  errorText: (error) => error?.message || String(error),
}));

const ACTION_NAMES = ["暂停", "继续", "终止", "僵尸", "重新执行", "删除"];
const STATUS_ACTIONS = {
  queued: ["暂停", "终止", "删除"],
  paused: ["继续", "终止", "删除"],
  running: ["终止", "僵尸"],
  cancelling: ["僵尸"],
  succeeded: ["重新执行", "删除"],
  failed: ["重新执行", "删除"],
  cancelled: ["重新执行", "删除"],
  abandoned: ["重新执行", "删除"],
};

function makeTask(status, taskId = 1) {
  return {
    task_id: taskId,
    name: `任务-${status}-${taskId}`,
    kind: "daily_ingest",
    status,
    progress_current: 0,
    progress_total: 0,
    retry_attempt: 0,
    auto_retry_limit: 0,
    params: {},
  };
}

function mockApi(tasks) {
  api.get.mockImplementation(async (url) => {
    if (url === "/api/tasks") return tasks;
    if (url.endsWith("/logs") || url.endsWith("/work-items")) return [];
    const match = url.match(/^\/api\/tasks\/(\d+)$/);
    if (match) {
      const taskId = Number(match[1]);
      return tasks.find((task) => task.task_id === taskId) || makeTask("queued", taskId);
    }
    throw new Error(`未 mock 的请求：${url}`);
  });
  api.post.mockResolvedValue({});
  api.del.mockResolvedValue({});
}

async function renderTasks(tasks, initialEntry = "/tasks") {
  mockApi(tasks);
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <TasksPage />
    </MemoryRouter>,
  );
  const first = tasks[0];
  await screen.findByText(`#${first.task_id} ${first.name}`);
}

function taskRow(task) {
  return screen.getByText(`#${task.task_id} ${task.name}`).closest("tr");
}

function actionName(name) {
  return new RegExp(name.split("").join("\\s*"));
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

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("任务状态操作矩阵", () => {
  it("按状态展示操作，并提供 paused 标签", async () => {
    const tasks = Object.keys(STATUS_ACTIONS).map((status, index) => makeTask(status, index + 1));
    await renderTasks(tasks);

    for (const task of tasks) {
      const row = within(taskRow(task));
      for (const name of ACTION_NAMES) {
        const button = row.queryByRole("button", { name: actionName(name) });
        if (STATUS_ACTIONS[task.status].includes(name)) {
          expect(button, `${task.status} 应展示${name}`).not.toBeNull();
        } else {
          expect(button, `${task.status} 不应展示${name}`).toBeNull();
        }
      }
    }
    expect(within(taskRow(tasks[1])).getByText("已暂停")).not.toBeNull();
  });

  it("状态筛选包含已暂停", async () => {
    const user = userEvent.setup();
    await renderTasks([makeTask("paused")]);

    await user.click(screen.getAllByRole("combobox")[1]);

    expect(await screen.findByRole("option", { name: "已暂停" })).not.toBeNull();
  });
});

describe("任务操作请求", () => {
  it.each([
    ["queued", "暂停", "确认暂停", "pause"],
    ["paused", "继续", "确认继续", "resume"],
    ["running", "终止", "确认终止", "cancel"],
  ])("%s 状态确认后提交 %s", async (status, buttonName, confirmName, verb) => {
    const user = userEvent.setup();
    const task = makeTask(status);
    await renderTasks([task]);

    await user.click(within(taskRow(task)).getByRole("button", { name: actionName(buttonName) }));
    expect(api.post).not.toHaveBeenCalled();
    if (verb === "cancel") {
      expect(screen.getByText("将在安全检查点停止，阻塞中的外部调用可能暂不响应")).not.toBeNull();
    }
    await user.click(screen.getByRole("button", { name: confirmName }));

    await waitFor(() => expect(api.post).toHaveBeenCalledWith(`/api/tasks/1/${verb}`));
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  it("终态任务直接提交重新执行", async () => {
    const user = userEvent.setup();
    const task = makeTask("failed");
    await renderTasks([task]);
    api.post.mockResolvedValue({ ...makeTask("queued", 2), parent_task_id: 1 });

    await user.click(within(taskRow(task)).getByRole("button", { name: actionName("重新执行") }));

    await waitFor(() => expect(api.post).toHaveBeenCalledWith("/api/tasks/1/retry"));
    expect(api.post).toHaveBeenCalledTimes(1);
  });

  it("确认删除后调用 DELETE、关闭 Drawer 且不再加载已删除详情", async () => {
    const user = userEvent.setup();
    const task = makeTask("succeeded", 7);
    await renderTasks([task], "/tasks?task=7");
    const drawer = await screen.findByRole("dialog");
    await within(drawer).findByRole("button", { name: actionName("删除") });
    const detailRequestsBefore = api.get.mock.calls.filter(([url]) => url === "/api/tasks/7").length;

    await user.click(within(drawer).getByRole("button", { name: actionName("删除") }));
    expect(api.del).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "确认删除" }));

    await waitFor(() => expect(api.del).toHaveBeenCalledWith("/api/tasks/7"));
    await waitFor(() => expect(document.querySelector(".ant-drawer-open")).toBeNull());
    expect(api.del).toHaveBeenCalledTimes(1);
    expect(api.get.mock.calls.filter(([url]) => url === "/api/tasks/7")).toHaveLength(detailRequestsBefore);
    expect(api.get).toHaveBeenCalledWith(
      "/api/tasks",
      { kind: undefined, status: undefined, limit: 100 },
    );
  });
});
