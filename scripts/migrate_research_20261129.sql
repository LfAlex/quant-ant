-- P2-7 研究笔记与档案。
-- 档案：按类型归档日内产物（决策报告/策略版本/回测/信号日/个股快照），
-- 用 dedupe_key 保证同一份内容重复归档只留一行。
-- 笔记：自由文本 + 标签，可关联档案/交易日/策略/个股。

CREATE TABLE IF NOT EXISTS research_archive (
  archive_id   bigserial PRIMARY KEY,
  archive_type varchar(24) NOT NULL,
  trade_date   date,
  strategy_id  integer,
  symbol       varchar(16),
  title        varchar(200) NOT NULL,
  summary      text NOT NULL DEFAULT '',
  payload      jsonb NOT NULL,
  content_hash varchar(64) NOT NULL,
  dedupe_key   varchar(255) NOT NULL UNIQUE,
  code_version varchar(64),
  archived_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_research_archive_type_date
  ON research_archive (archive_type, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_research_archive_symbol
  ON research_archive (symbol, trade_date DESC);

CREATE TABLE IF NOT EXISTS research_note (
  note_id     bigserial PRIMARY KEY,
  title       varchar(200) NOT NULL,
  body        text NOT NULL DEFAULT '',
  tags        text[] NOT NULL DEFAULT '{}',
  archive_id  bigint REFERENCES research_archive (archive_id) ON DELETE SET NULL,
  trade_date  date,
  strategy_id integer,
  symbol      varchar(16),
  stock_name  varchar(64),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_research_note_updated ON research_note (updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_research_note_symbol ON research_note (symbol);
CREATE INDEX IF NOT EXISTS idx_research_note_tags ON research_note USING gin (tags);
