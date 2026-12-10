-- 2026-11-29 舆情信号化（P1-6）：个股日度讨论热度、环比与异动标记。
-- 由 social_ingest 任务在评分之后聚合写入；只读端点为 /api/social/signals。
-- 热度公式：帖内互动 log 缩放后按作者评分加权求和（见 quant/data/social/signals.py）。

CREATE TABLE IF NOT EXISTS social_stock_daily (
  trade_date    date NOT NULL,
  symbol        varchar(16) NOT NULL,
  name          varchar(64),
  posts         integer NOT NULL,
  authors       integer NOT NULL,
  views         bigint NOT NULL DEFAULT 0,
  replies       bigint NOT NULL DEFAULT 0,
  author_weight real NOT NULL DEFAULT 0,
  heat          real NOT NULL,
  heat_change   real,
  heat_z        real,
  pct_rank      real,
  surge         boolean NOT NULL DEFAULT false,
  updated_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trade_date, symbol)
);
CREATE INDEX IF NOT EXISTS idx_social_stock_daily_symbol
  ON social_stock_daily (symbol, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_social_stock_daily_surge
  ON social_stock_daily (trade_date DESC, surge, heat DESC);

-- 每日最多一条汇总告警（top_n 只个股），默认开启：热度异动是低噪声的强信号。
INSERT INTO alert_rule (rule_key, name, kind, severity, params) VALUES
  ('social_surge', '舆情热度异动', 'social', 'info',
   '{"min_posts": 5, "top_n": 3}'::jsonb)
ON CONFLICT (rule_key) DO NOTHING;
