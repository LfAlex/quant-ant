BEGIN;
INSERT INTO app_menu(code,path,label,group_code,group_label,group_sort,sort,admin_only)
VALUES ('strategy.rollouts','/lab/rollouts','因子升级','strategy','策略研究',30,28,false),
       ('strategy.backfill','/lab/backfill','因子回填','strategy','策略研究',30,29,false)
ON CONFLICT (code) DO NOTHING;
INSERT INTO app_role_menu(role_id,menu_id)
SELECT rights.role_id, target.menu_id
FROM app_role_menu rights JOIN app_menu source ON source.menu_id=rights.menu_id
CROSS JOIN app_menu target
WHERE source.code='strategy.publish' AND target.code IN ('strategy.rollouts','strategy.backfill')
ON CONFLICT DO NOTHING;
COMMIT;
