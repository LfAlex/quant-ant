-- 仅用于全新测试库，已有部署可自定义角色权限和分组。
DO $$
BEGIN
  IF (SELECT count(*) FROM watchlist_group WHERE is_default) <> 1 THEN
    RAISE EXCEPTION 'Expected one default watchlist group';
  END IF;
  IF (SELECT count(DISTINCT (r.code, m.code))
      FROM app_role_menu rm
      JOIN app_role r USING (role_id)
      JOIN app_menu m USING (menu_id)
      WHERE r.code IN ('super_admin', 'default')
        AND m.code IN ('strategy.lab', 'strategy.publish', 'strategy.rollouts', 'strategy.backfill')) <> 8 THEN
    RAISE EXCEPTION 'Missing initial strategy menu grants';
  END IF;
  PERFORM alloc_price, alloc_ratio FROM corporate_event_ruling LIMIT 0;
END $$;
