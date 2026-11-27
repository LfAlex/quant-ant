\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE kline_training_action
  ADD COLUMN IF NOT EXISTS period varchar(8),
  ADD COLUMN IF NOT EXISTS execution_index integer;

ALTER TABLE kline_training_action
  DROP CONSTRAINT IF EXISTS kline_training_action_period_check;

ALTER TABLE kline_training_action
  ADD CONSTRAINT kline_training_action_period_check
  CHECK (period IN ('day', 'week', 'month'));

COMMIT;
