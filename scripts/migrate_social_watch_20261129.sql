-- 博主发言监听 + 任务中心 kind=social_watch（2026-11-29）
-- 幂等：可重复执行。
CREATE TABLE IF NOT EXISTS social_watch (
  platform        varchar(16) NOT NULL,
  author_id       varchar(64) NOT NULL,
  author_name     text NOT NULL DEFAULT '',
  profile_url     text NOT NULL DEFAULT '',
  baseline_at     timestamptz,
  last_checked_at timestamptz,
  last_new_at     timestamptz,
  last_status     varchar(16),
  last_error      text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (platform, author_id)
);
CREATE INDEX IF NOT EXISTS idx_social_watch_new
  ON social_watch (last_new_at DESC NULLS LAST);

ALTER TABLE task_definition DROP CONSTRAINT IF EXISTS task_definition_kind_check;
ALTER TABLE task_definition ADD CONSTRAINT task_definition_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh', 'social_ingest', 'social_watch'));

ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest',
   'board_refresh', 'index_refresh', 'social_ingest', 'social_watch'));
