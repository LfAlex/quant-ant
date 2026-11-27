\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE factor_registry
  ADD COLUMN IF NOT EXISTS source_type varchar(16) NOT NULL DEFAULT 'system';
ALTER TABLE factor_registry DROP CONSTRAINT IF EXISTS factor_registry_source_type_check;
ALTER TABLE factor_registry ADD CONSTRAINT factor_registry_source_type_check
  CHECK (source_type IN ('manual', 'system'));

COMMIT;
