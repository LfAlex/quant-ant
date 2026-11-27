\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_status_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_status_check CHECK (status IN
  ('queued', 'paused', 'running', 'succeeded', 'failed', 'cancelling', 'cancelled', 'abandoned'));

COMMIT;
