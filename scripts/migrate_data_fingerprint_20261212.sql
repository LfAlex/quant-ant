-- 票 99：数据指纹修订台账
-- 用法：psql -h 127.0.0.1 -U quant -d quant -f scripts/migrate_data_fingerprint_20261212.sql

CREATE TABLE IF NOT EXISTS data_fingerprint (
  fingerprint_date date NOT NULL,
  scope            varchar(32) NOT NULL,
  content_hash     varchar(64) NOT NULL,
  row_count        integer,
  detail           jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (fingerprint_date, scope)
);
CREATE INDEX IF NOT EXISTS idx_data_fingerprint_scope
  ON data_fingerprint (scope, fingerprint_date);

CREATE TABLE IF NOT EXISTS data_fingerprint_revision (
  revision_id   bigserial PRIMARY KEY,
  fingerprint_date date NOT NULL,
  scope         varchar(32) NOT NULL,
  old_hash      varchar(64) NOT NULL,
  old_row_count integer,
  new_hash      varchar(64) NOT NULL,
  new_row_count integer,
  row_delta     integer,
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  detected_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_fingerprint_revision_scope
  ON data_fingerprint_revision (scope, fingerprint_date);
