\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS task_run (
  task_id             bigserial PRIMARY KEY,
  name                varchar(160) NOT NULL,
  kind                varchar(32) NOT NULL,
  template            varchar(32) NOT NULL,
  status              varchar(16) NOT NULL DEFAULT 'queued',
  params              jsonb NOT NULL DEFAULT '{}'::jsonb,
  progress_current    integer NOT NULL DEFAULT 0 CHECK (progress_current >= 0),
  progress_total      integer CHECK (progress_total IS NULL OR progress_total >= 0),
  result              jsonb,
  error               text,
  source_type         varchar(32),
  source_id           varchar(64),
  parent_task_id      bigint REFERENCES task_run(task_id) ON DELETE SET NULL,
  cancel_requested_at timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  started_at          timestamptz,
  finished_at         timestamptz,
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT task_run_kind_check CHECK (kind IN ('daily_ingest', 'daily_pipeline', 'strategy_backtest')),
  CONSTRAINT task_run_status_check CHECK (status IN
    ('queued', 'running', 'succeeded', 'failed', 'cancelling', 'cancelled', 'abandoned')),
  UNIQUE (source_type, source_id)
);
CREATE INDEX IF NOT EXISTS idx_task_run_created_at ON task_run(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_run_status ON task_run(status);

CREATE TABLE IF NOT EXISTS task_log (
  log_id      bigserial PRIMARY KEY,
  task_id     bigint NOT NULL REFERENCES task_run(task_id) ON DELETE CASCADE,
  level       varchar(16) NOT NULL DEFAULT 'info',
  message     text NOT NULL,
  detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_task_log_task_id ON task_log(task_id, log_id);

INSERT INTO task_run
  (name, kind, template, status, params, result, error, source_type, source_id,
   created_at, started_at, finished_at, updated_at)
SELECT
  '日终链路 ' || trade_date::text,
  'daily_pipeline', 'daily_pipeline',
  CASE status
    WHEN 'done' THEN 'succeeded'
    WHEN 'degraded' THEN 'succeeded'
    WHEN 'failed' THEN 'failed'
    WHEN 'abandoned' THEN 'abandoned'
    ELSE 'running'
  END,
  jsonb_build_object('trade_date', trade_date, 'mode', mode),
  jsonb_build_object('status', status, 'steps', steps),
  error,
  'pipeline_run', run_id::text,
  started_at, started_at, finished_at, COALESCE(finished_at, started_at)
FROM pipeline_run
ON CONFLICT (source_type, source_id) DO NOTHING;

INSERT INTO task_run
  (name, kind, template, status, params, progress_total, progress_current,
   result, error, source_type, source_id, created_at, started_at, finished_at, updated_at)
SELECT
  COALESCE(s.name || ' 回测', '策略回测 #' || r.run_id),
  'strategy_backtest', 'strategy_backtest',
  CASE r.status
    WHEN 'done' THEN 'succeeded'
    WHEN 'failed' THEN 'failed'
    WHEN 'cancelled' THEN 'cancelled'
    WHEN 'abandoned' THEN 'abandoned'
    ELSE 'running'
  END,
  r.params,
  CASE WHEN r.status IN ('done', 'failed', 'cancelled', 'abandoned') THEN 1 ELSE NULL END,
  CASE WHEN r.status IN ('done', 'failed', 'cancelled', 'abandoned') THEN 1 ELSE 0 END,
  COALESCE(r.metrics, '{}'::jsonb),
  r.metrics->>'error',
  'backtest_run', r.run_id::text,
  r.created_at, r.created_at,
  CASE WHEN r.status IN ('done', 'failed', 'cancelled', 'abandoned') THEN r.created_at ELSE NULL END,
  r.created_at
FROM backtest_run r
LEFT JOIN strategy_config s ON s.strategy_id = r.strategy_id
ON CONFLICT (source_type, source_id) DO NOTHING;

COMMIT;
