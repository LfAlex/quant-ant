-- 龙虎榜按上榜原因拆分存储。
--
-- 同一股票同一交易日可能同时命中多张榜，例如 2026-11-27 的华东重机同时有
-- 「日换手率达到20%的前5只证券」与「连续三个交易日内，跌幅偏离值累计达到20%的证券」，
-- 两张榜的汇总与席位金额互不相同。旧主键 (trade_date, symbol, seat_name) 会把
-- 两张榜的同一席位合并成一行（取买卖合计更大的一条），导致金额既不等于任何一张榜。
--
-- 新粒度：(trade_date, symbol, reason, seat_name)。reason 统一非空，
-- reason_scope 冗余存储「单日 / 多日累计」，供聚合 SQL 选择代表榜口径。

ALTER TABLE top_traders ALTER COLUMN reason SET DEFAULT '';
UPDATE top_traders SET reason = '' WHERE reason IS NULL;
ALTER TABLE top_traders ALTER COLUMN reason SET NOT NULL;

ALTER TABLE top_traders ADD COLUMN IF NOT EXISTS reason_scope varchar(16) NOT NULL DEFAULT '单日';

UPDATE top_traders SET reason_scope = CASE
    WHEN reason LIKE '%累计%' OR reason LIKE '%连续%' OR reason LIKE '%异常期间%'
      THEN '多日累计'
    ELSE '单日'
  END;

ALTER TABLE top_traders DROP CONSTRAINT IF EXISTS top_traders_pkey;
ALTER TABLE top_traders ADD CONSTRAINT top_traders_pkey
  PRIMARY KEY (trade_date, symbol, reason, seat_name);
