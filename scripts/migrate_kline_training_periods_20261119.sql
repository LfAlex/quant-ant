\set ON_ERROR_STOP on

BEGIN;

ALTER TABLE kline_training_action
  ADD COLUMN IF NOT EXISTS forced boolean NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS price_source varchar(8);

ALTER TABLE kline_training_action
  DROP CONSTRAINT IF EXISTS kline_training_action_session_id_revealed_index_key;

ALTER TABLE kline_training_action
  DROP CONSTRAINT IF EXISTS kline_training_action_price_source_check;

ALTER TABLE kline_training_action
  ADD CONSTRAINT kline_training_action_price_source_check
  CHECK (price_source IN ('open', 'close'));

COMMIT;
