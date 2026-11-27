\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE kline_training_session
  ADD COLUMN IF NOT EXISTS minute_cursor integer;

ALTER TABLE kline_training_action
  ADD COLUMN IF NOT EXISTS action_seq integer,
  ADD COLUMN IF NOT EXISTS decision_minute_cursor integer,
  ADD COLUMN IF NOT EXISTS execution_minute_cursor integer,
  ADD COLUMN IF NOT EXISTS revealed_minute_cursor integer;

WITH ranked_action AS (
  SELECT
    action_id,
    ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY action_id) AS action_seq
  FROM kline_training_action
)
UPDATE kline_training_action AS action
SET action_seq = ranked_action.action_seq
FROM ranked_action
WHERE action.action_id = ranked_action.action_id;

ALTER TABLE kline_training_action
  ALTER COLUMN action_seq SET NOT NULL;

ALTER TABLE kline_training_action
  DROP CONSTRAINT IF EXISTS kline_training_action_session_id_decision_index_key;

ALTER TABLE kline_training_action
  DROP CONSTRAINT IF EXISTS kline_training_action_session_id_action_seq_key;

ALTER TABLE kline_training_action
  ADD CONSTRAINT kline_training_action_session_id_action_seq_key
  UNIQUE (session_id, action_seq);

ALTER TABLE kline_training_action
  DROP CONSTRAINT IF EXISTS kline_training_action_period_check;

ALTER TABLE kline_training_action
  ADD CONSTRAINT kline_training_action_period_check
  CHECK (period IN ('day', 'week', 'month', 'intraday', '5', '10', '15', '30', '60'));

COMMIT;
