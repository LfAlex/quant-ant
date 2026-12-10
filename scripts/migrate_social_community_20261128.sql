-- 社区舆情扩展：同花顺股吧热门话题 / 热帖评论（2026-11-28）
-- 幂等：可重复执行。
-- 口径：hot_rank 是该股票本轮热榜内的名次，跨股票不可比；
-- 评论 published_at 允许 NULL（热榜预览评论不带时间），未知 ≠ 0。

ALTER TABLE social_post ADD COLUMN IF NOT EXISTS hot_rank integer;

CREATE TABLE IF NOT EXISTS social_post_comment (
  id              bigserial PRIMARY KEY,
  platform        varchar(16) NOT NULL,
  post_id         varchar(64) NOT NULL,
  comment_key     varchar(96) NOT NULL,
  comment_id      varchar(64),
  root_id         varchar(64),
  author_id       varchar(64) NOT NULL,
  author_name     text,
  content         text NOT NULL,
  published_at    timestamptz,
  reply_count     integer,
  like_count      integer,
  is_author_reply boolean NOT NULL DEFAULT false,
  raw             jsonb NOT NULL DEFAULT '{}'::jsonb,
  crawled_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (platform, post_id, comment_key)
);
CREATE INDEX IF NOT EXISTS idx_social_post_comment_lookup
  ON social_post_comment (platform, post_id, published_at DESC NULLS LAST, id);

-- 个股热门话题：相关社区、社区投票、情绪指标快照。
CREATE TABLE IF NOT EXISTS social_stock_topic (
  id          bigserial PRIMARY KEY,
  platform    varchar(16) NOT NULL,
  symbol      varchar(16) NOT NULL,
  topic_date  date NOT NULL,
  topic_type  varchar(16) NOT NULL,
  title       text NOT NULL,
  talk_num    integer,
  jump_url    text,
  extra       jsonb NOT NULL DEFAULT '{}'::jsonb,
  crawled_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (platform, symbol, topic_date, topic_type, title)
);
CREATE INDEX IF NOT EXISTS idx_social_stock_topic_lookup
  ON social_stock_topic (platform, symbol, topic_date DESC);
