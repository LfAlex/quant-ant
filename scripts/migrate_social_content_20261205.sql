-- 票 72：正文补采、一帖多股标注、帖子观点抽取。
-- 幂等：ADD COLUMN IF NOT EXISTS / CREATE TABLE IF NOT EXISTS，重跑不报错。
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS detail_status varchar(16);
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS detail_fetched_at timestamptz;
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS detail_error text;

CREATE TABLE IF NOT EXISTS social_post_symbol (
  platform   varchar(16) NOT NULL,
  post_id    varchar(64) NOT NULL,
  symbol     varchar(16) NOT NULL,
  confidence real NOT NULL DEFAULT 1.0,
  source     varchar(16) NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (platform, post_id, symbol)
);
CREATE INDEX IF NOT EXISTS idx_social_post_symbol_symbol
  ON social_post_symbol (symbol, created_at DESC);

CREATE TABLE IF NOT EXISTS social_post_analysis (
  platform          varchar(16) NOT NULL,
  post_id           varchar(64) NOT NULL,
  model             varchar(64) NOT NULL,
  content_hash      varchar(64) NOT NULL,
  prompt_hash       varchar(64) NOT NULL DEFAULT '',
  status            varchar(24) NOT NULL,
  stance            varchar(8),
  horizon           varchar(8),
  theme             varchar(64),
  quote             text,
  error             text,
  latency_ms        integer,
  prompt_tokens     integer,
  completion_tokens integer,
  code_version      varchar(64),
  created_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (platform, post_id, model, content_hash)
);
