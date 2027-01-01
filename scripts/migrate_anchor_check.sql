BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE task_definition DROP CONSTRAINT task_definition_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_kind_check CHECK (kind IN
  ('daily_ingest','daily_pipeline','strategy_backtest','replay_ingest','board_refresh',
   'index_refresh','anchor_check','social_ingest','social_watch','walk_forward'));
ALTER TABLE task_run DROP CONSTRAINT task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest','daily_pipeline','strategy_backtest','replay_ingest','board_refresh',
   'index_refresh','anchor_check','social_ingest','social_watch','walk_forward','ai_research_trial',
   'factor_backfill'));
COMMIT;
