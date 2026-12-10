-- 任务中心新增 kind=index_refresh（大盘指数日线刷新，每天 22:00）。
-- 幂等：先 DROP IF EXISTS 再 ADD；重跑不报错。
ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh'));

ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh'));
