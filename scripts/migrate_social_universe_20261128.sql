-- 社区采集股票宇宙：记录入选规则与最后命中日期，支持保留期移除（2026-11-28）
-- 幂等：可重复执行。

CREATE TABLE IF NOT EXISTS social_universe (
  symbol         varchar(16) PRIMARY KEY,
  first_selected date NOT NULL,
  last_selected  date NOT NULL,       -- 最后一次被选股规则命中的交易日
  sources        jsonb NOT NULL DEFAULT '[]'::jsonb,  -- 当日命中来源
  updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_social_universe_last_selected
  ON social_universe (last_selected);
