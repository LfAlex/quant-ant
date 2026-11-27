-- 因子中文名称与详细说明；空默认值仅用于迁移兼容，完成后由 bootstrap/CRUD 回填。
\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE factor_registry
  ADD COLUMN IF NOT EXISTS display_name varchar(128) NOT NULL DEFAULT '';
ALTER TABLE factor_registry
  ADD COLUMN IF NOT EXISTS description text NOT NULL DEFAULT '';

COMMIT;
