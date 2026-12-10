-- 票 83：战法库菜单（策略研究分组）
INSERT INTO app_menu
  (code, path, label, group_code, group_label, group_sort, sort, admin_only)
VALUES
  ('strategy.library', '/strategy-library', '战法库', 'strategy', '策略研究', 30, 25, false)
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
WHERE r.code IN ('super_admin', 'default') AND m.code = 'strategy.library'
ON CONFLICT DO NOTHING;
