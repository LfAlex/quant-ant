-- P2-9 策略 walk-forward 复验（固定当前配置，滚动训练/样本外检验）
CREATE TABLE IF NOT EXISTS strategy_walk_forward (
  wf_id          bigserial PRIMARY KEY,
  strategy_id    integer NOT NULL REFERENCES strategy_config(strategy_id) ON DELETE CASCADE,
  strategy_name  varchar(160) NOT NULL,
  status         varchar(16) NOT NULL DEFAULT 'running'
                 CHECK (status IN ('running', 'done', 'failed', 'cancelled')),
  params         jsonb NOT NULL DEFAULT '{}'::jsonb,
  folds          jsonb NOT NULL DEFAULT '[]'::jsonb,
  summary        jsonb NOT NULL DEFAULT '{}'::jsonb,
  error          text,
  task_id        bigint,
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_strategy_walk_forward_strategy
  ON strategy_walk_forward (strategy_id, wf_id DESC);

CREATE INDEX IF NOT EXISTS idx_strategy_walk_forward_created
  ON strategy_walk_forward (created_at DESC);

ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh', 'social_ingest', 'social_watch', 'walk_forward'));

ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh', 'social_ingest', 'social_watch', 'walk_forward'));
