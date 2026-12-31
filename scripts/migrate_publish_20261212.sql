-- 发布事务（票 110，2026-12-12）：审批模式与回滚可空快照
-- 幂等：可重复执行。运行方式：
--   PGPASSWORD=quant psql -h 127.0.0.1 -U quant -d quant -f scripts/migrate_publish_20261212.sql

BEGIN;

LOCK TABLE publish_record IN ACCESS EXCLUSIVE MODE;

-- 回滚没有研究快照，只审计版本前后关系
ALTER TABLE publish_record ALTER COLUMN snapshot_id DROP NOT NULL;

-- 双人审批 vs 单人降级（同一账号发布 + 二次确认 + 必填理由）
ALTER TABLE publish_record
  ADD COLUMN IF NOT EXISTS approval_mode varchar(16) NOT NULL DEFAULT 'dual';
ALTER TABLE publish_record DROP CONSTRAINT IF EXISTS publish_record_approval_mode_check;
ALTER TABLE publish_record ADD CONSTRAINT publish_record_approval_mode_check
  CHECK (approval_mode IN ('dual','degraded_single'));

-- 生效时点解析：按策略名 + 日期倒序取 to_version
CREATE INDEX IF NOT EXISTS idx_publish_record_effective
  ON publish_record (strategy_id, effective_from DESC);

COMMIT;
