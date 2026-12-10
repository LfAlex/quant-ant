-- 同名策略只允许一个 active 版本。
-- 先退休每个名字下除最新版本外的 active 行（保留版本号最大者），再建唯一部分索引。
BEGIN;

WITH ranked AS (
  SELECT strategy_id,
         row_number() OVER (
           PARTITION BY name
           ORDER BY version DESC, created_at DESC, strategy_id DESC
         ) AS rn
  FROM strategy_config
  WHERE status = 'active'
)
UPDATE strategy_config s
SET status = 'retired'
FROM ranked r
WHERE s.strategy_id = r.strategy_id
  AND r.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_config_active_name
  ON strategy_config (name)
  WHERE status = 'active';

COMMIT;
