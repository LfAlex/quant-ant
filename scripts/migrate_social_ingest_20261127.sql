-- 任务中心新增 kind=social_ingest（社区舆情采集，每天 21:00）。
-- 幂等：先 DROP IF EXISTS 再 ADD；重跑不报错。
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh', 'social_ingest'));

ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh', 'social_ingest'));
