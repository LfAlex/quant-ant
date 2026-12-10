-- 2026-11-30 管理页新增「日终锁管理」：查看 advisory lock 持锁会话并主动释放僵尸锁。
-- 幂等：可重复执行。

INSERT INTO app_menu
  (code, path, label, group_code, group_label, group_sort, sort, admin_only)
VALUES
  ('admin.pipeline-lock', '/admin/pipeline-lock', '日终锁管理', 'admin', '系统管理', 90, 40, true)
ON CONFLICT (code) DO UPDATE SET
  path = EXCLUDED.path,
  label = EXCLUDED.label,
  group_code = EXCLUDED.group_code,
  group_label = EXCLUDED.group_label,
  group_sort = EXCLUDED.group_sort,
  sort = EXCLUDED.sort,
  admin_only = EXCLUDED.admin_only,
  updated_at = now();

INSERT INTO app_role_menu (role_id, menu_id)
SELECT r.role_id, m.menu_id
FROM app_role r CROSS JOIN app_menu m
WHERE r.code = 'super_admin' AND m.code = 'admin.pipeline-lock'
ON CONFLICT DO NOTHING;
