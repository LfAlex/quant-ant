-- 决策报告版本快照：每次内容变化都留一份，最新版本仍写 decision_report。
CREATE TABLE IF NOT EXISTS decision_report_history (
  history_id   bigserial PRIMARY KEY,
  trade_date   date NOT NULL,
  payload      jsonb NOT NULL,
  content_hash varchar(64) NOT NULL,
  code_version varchar(64),
  generated_at timestamptz NOT NULL,
  saved_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trade_date, content_hash)
);

CREATE INDEX IF NOT EXISTS idx_decision_history_date
  ON decision_report_history (trade_date DESC, saved_at DESC);

-- 把当前最新版本回填为第一条历史（幂等）。
INSERT INTO decision_report_history
  (trade_date, payload, content_hash, code_version, generated_at)
SELECT trade_date, payload, content_hash, code_version, generated_at
FROM decision_report
ON CONFLICT (trade_date, content_hash) DO NOTHING;
