// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { adminApi } from "../../api.js";
import AdminMenusPage from "./AdminMenusPage.jsx";
import AdminRolesPage from "./AdminRolesPage.jsx";
import AdminUsersPage from "./AdminUsersPage.jsx";

vi.mock("../../api.js", () => ({
  adminApi: {
    users: vi.fn(),
    roles: vi.fn(),
    audit: vi.fn(),
    createUser: vi.fn(),
    updateUser: vi.fn(),
    resetPassword: vi.fn(),
    menus: vi.fn(),
    updateMenu: vi.fn(),
  },
  errorText: (error) => error?.message || String(error),
}));

const USERS = [
  {
    user_id: 1, username: "admin", display_name: "管理员", role_code: "super_admin",
    role_name: "超级管理员", is_super: true, is_active: true,
    must_change_password: false, last_login_at: "2026-11-29T21:00:00+08:00",
  },
  {
    user_id: 2, username: "testuser", display_name: "测试用户", role_code: "default",
    role_name: "普通用户", is_super: false, is_active: true,
    must_change_password: true, last_login_at: null,
  },
];

const ROLES = [
  {
    role_id: 1, code: "super_admin", name: "超级管理员", description: "",
    is_super: true, is_system: true, menu_ids: [1, 2, 3], user_count: 1,
  },
  {
    role_id: 2, code: "default", name: "普通用户", description: "默认角色",
    is_super: false, is_system: true, menu_ids: [1, 2], user_count: 1,
  },
];

const MENUS = [
  {
    menu_id: 1, code: "overview.brief", path: "/brief", label: "每日简报",
    group_code: "overview", group_label: "总览", group_sort: 10, sort: 10,
    admin_only: false, visible: true,
  },
  {
    menu_id: 23, code: "admin.users", path: "/admin/users", label: "用户管理",
    group_code: "admin", group_label: "系统管理", group_sort: 60, sort: 10,
    admin_only: true, visible: true,
  },
];

const AUDIT = [
  {
    log_id: 1, action: "admin.user_create", target: "testuser",
    detail: { role_code: "default" }, created_at: "2026-11-29T21:57:01+08:00", actor: "admin",
  },
];

describe("admin pages", () => {
  beforeEach(() => {
    window.matchMedia = vi.fn(() => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));
    adminApi.users.mockResolvedValue(USERS);
    adminApi.roles.mockResolvedValue(ROLES);
    adminApi.audit.mockResolvedValue(AUDIT);
    adminApi.menus.mockResolvedValue(MENUS);
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("用户列表展示角色与需改密标记", async () => {
    render(<AdminUsersPage />);
    const cells = await screen.findAllByText("testuser");
    const row = cells.map((cell) => cell.closest("tr")).find((tr) => tr.textContent.includes("普通用户"));
    expect(within(row).getByText("普通用户")).toBeTruthy();
    expect(within(row).getByText("是")).toBeTruthy();
    expect(screen.getByText("admin.user_create")).toBeTruthy();
  });

  it("角色页展示用户数，超管角色不可分配菜单", async () => {
    render(<AdminRolesPage />);
    expect(await screen.findByText("super_admin")).toBeTruthy();
    const defaultRow = screen.getByText("默认角色").closest("tr");
    expect(within(defaultRow).getByText("1")).toBeTruthy();
    const superRow = screen.getByText("超级管理员").closest("tr");
    const assignButton = within(superRow).getByRole("button", { name: "分配菜单" });
    expect(assignButton.disabled).toBe(true);
  });

  it("菜单页切换可见状态调用接口", async () => {
    adminApi.updateMenu.mockResolvedValue({ ...MENUS[0], visible: false });
    render(<AdminMenusPage />);
    expect(await screen.findByText("每日简报")).toBeTruthy();
    const switches = screen.getAllByRole("switch");
    fireEvent.click(switches[0]);
    await waitFor(() => expect(adminApi.updateMenu).toHaveBeenCalledWith(1, { visible: false }));
    expect(screen.queryByText("用户管理")).toBeTruthy();
  });
});
