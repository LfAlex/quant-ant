\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE task_run ADD COLUMN IF NOT EXISTS run_at timestamptz NOT NULL DEFAULT now();
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS idempotency_key varchar(128);
CREATE UNIQUE INDEX IF NOT EXISTS uq_task_run_idempotency_key
  ON task_run(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_run_due ON task_run(run_at, task_id) WHERE status = 'queued';

ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check
  CHECK (kind IN ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest'));

CREATE TABLE IF NOT EXISTS task_work_item (
  work_item_id   bigserial PRIMARY KEY,
  task_id        bigint NOT NULL REFERENCES task_run(task_id) ON DELETE CASCADE,
  unit_key       varchar(192) NOT NULL,
  channel        varchar(32) NOT NULL,
  status         varchar(16) NOT NULL DEFAULT 'queued',
  row_count      integer,
  result         jsonb NOT NULL DEFAULT '{}'::jsonb,
  error          text,
  source_task_id bigint REFERENCES task_run(task_id) ON DELETE SET NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  started_at     timestamptz,
  finished_at    timestamptz,
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (task_id, unit_key),
  CONSTRAINT task_work_item_status_check CHECK (status IN
    ('queued', 'running', 'succeeded', 'failed', 'skipped', 'cancelled'))
);
CREATE INDEX IF NOT EXISTS idx_task_work_item_task ON task_work_item(task_id, work_item_id);

COMMIT;
