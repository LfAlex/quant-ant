\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS task_definition (
  definition_id      bigserial PRIMARY KEY,
  name               varchar(160) NOT NULL CHECK (btrim(name) <> ''),
  kind               varchar(32) NOT NULL,
  params             jsonb NOT NULL DEFAULT '{}'::jsonb,
  schedule_type      varchar(16) NOT NULL,
  run_at             timestamptz,
  daily_time         time,
  trade_date_offset  integer NOT NULL DEFAULT 0,
  enabled            boolean NOT NULL DEFAULT true,
  next_run_at        timestamptz,
  last_error         text,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT task_definition_kind_check CHECK (kind IN
    ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest')),
  CONSTRAINT task_definition_schedule_check CHECK (schedule_type IN ('now', 'once', 'daily')),
  CONSTRAINT task_definition_daily_kind_check CHECK
    (schedule_type <> 'daily' OR kind <> 'strategy_backtest')
);
CREATE INDEX IF NOT EXISTS idx_task_definition_due
  ON task_definition(next_run_at, definition_id) WHERE enabled AND next_run_at IS NOT NULL;

ALTER TABLE task_run ADD COLUMN IF NOT EXISTS definition_id bigint;
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS occurrence_key varchar(96);
ALTER TABLE task_run DROP CONSTRAINT IF EXISTS fk_task_run_definition;
ALTER TABLE task_run ADD CONSTRAINT fk_task_run_definition
  FOREIGN KEY (definition_id) REFERENCES task_definition(definition_id) ON DELETE SET NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_task_run_definition_occurrence
  ON task_run(definition_id, occurrence_key)
  WHERE definition_id IS NOT NULL AND occurrence_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_run_definition ON task_run(definition_id, task_id DESC);

COMMIT;
