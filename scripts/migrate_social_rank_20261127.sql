-- 社区舆情扩展：平台人气个股榜 + 作者关注/持仓个股（2026-11-27）
-- 幂等：可重复执行。

CREATE TABLE IF NOT EXISTS social_stock_rank (
  id          bigserial PRIMARY KEY,
  platform    varchar(16) NOT NULL,
  board       varchar(24) NOT NULL,
  rank_date   date NOT NULL,
  symbol      varchar(16) NOT NULL,
  name        text,
  rank        integer NOT NULL,
  heat        double precision,
  change_pct  double precision,
  rank_change integer,
  concepts    jsonb NOT NULL DEFAULT '[]'::jsonb,
  extra       jsonb NOT NULL DEFAULT '{}'::jsonb,
  crawled_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (platform, board, rank_date, symbol)
);

CREATE INDEX IF NOT EXISTS idx_social_stock_rank_lookup
  ON social_stock_rank (platform, board, rank_date, rank);

CREATE TABLE IF NOT EXISTS social_author_stock (
  platform    varchar(16) NOT NULL,
  author_id   varchar(64) NOT NULL,
  symbol      varchar(16) NOT NULL,
  signal      varchar(16) NOT NULL,
  first_seen  date NOT NULL,
  last_seen   date NOT NULL,
  hits        integer NOT NULL DEFAULT 1,
  evidence    jsonb NOT NULL DEFAULT '[]'::jsonb,
  PRIMARY KEY (platform, author_id, symbol, signal)
);

CREATE INDEX IF NOT EXISTS idx_social_author_stock_symbol
  ON social_author_stock (symbol, last_seen DESC);
