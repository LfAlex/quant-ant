\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS schedule_time time;
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS date_offset integer NOT NULL DEFAULT 0;
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS date_rule varchar(24) NOT NULL DEFAULT 'trading_day';
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS fixed_date date;
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS weekdays jsonb NOT NULL DEFAULT '[]'::jsonb;
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS month_day integer;
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS auto_retry_limit integer NOT NULL DEFAULT 0;
ALTER TABLE task_definition ADD COLUMN IF NOT EXISTS auto_retry_interval_seconds integer NOT NULL DEFAULT 300;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_name = 'task_definition' AND column_name = 'daily_time'
  ) THEN
    UPDATE task_definition SET schedule_time = daily_time WHERE schedule_time IS NULL;
  END IF;
  IF EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_name = 'task_definition' AND column_name = 'trade_date_offset'
  ) THEN
    UPDATE task_definition SET date_offset = trade_date_offset;
  END IF;
END $$;

ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_schedule_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_schedule_check
  CHECK (schedule_type IN ('now', 'once', 'daily', 'weekly', 'monthly'));
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_daily_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_periodic_kind_check
  CHECK (schedule_type NOT IN ('daily', 'weekly', 'monthly') OR kind <> 'strategy_backtest');
ALTER TABLE task_definition DROP COLUMN IF EXISTS daily_time;
ALTER TABLE task_definition DROP COLUMN IF EXISTS trade_date_offset;

ALTER TABLE task_run ADD COLUMN IF NOT EXISTS auto_retry_limit integer NOT NULL DEFAULT 0;
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS auto_retry_interval_seconds integer NOT NULL DEFAULT 300;
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS retry_root_task_id bigint;
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS retry_attempt integer NOT NULL DEFAULT 0;
ALTER TABLE task_run ADD COLUMN IF NOT EXISTS next_retry_at timestamptz;
ALTER TABLE task_run ALTER COLUMN occurrence_key TYPE varchar(160);
ALTER TABLE task_run DROP CONSTRAINT IF EXISTS fk_task_run_retry_root;
ALTER TABLE task_run ADD CONSTRAINT fk_task_run_retry_root
  FOREIGN KEY (retry_root_task_id) REFERENCES task_run(task_id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS idx_task_run_retry_due
  ON task_run(next_retry_at, task_id)
  WHERE status = 'failed' AND next_retry_at IS NOT NULL;

COMMIT;
