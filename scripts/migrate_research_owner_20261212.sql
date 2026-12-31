-- AI 研究项目归属（票 111，2026-12-12）：研究员按 owner 隔离项目
-- 幂等：可重复执行。运行方式：
--   PGPASSWORD=quant psql -h 127.0.0.1 -U quant -d quant -f scripts/migrate_research_owner_20261212.sql

BEGIN;

ALTER TABLE research_campaign ADD COLUMN IF NOT EXISTS owner_id integer;

CREATE INDEX IF NOT EXISTS idx_research_campaign_owner
  ON research_campaign (owner_id, created_at DESC);

COMMIT;
