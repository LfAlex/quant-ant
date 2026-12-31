-- 制度参数时间表接入撮合与费用（票 93，2026-12-12）
-- 幂等：可重复执行。执行后需运行 scripts/migrate_backtest_fee_semantics.py
-- 把存量策略的 fee 从绝对费率迁移为乘子并重算血缘哈希。

BEGIN;

LOCK TABLE market_rule_version, strategy_config IN ACCESS EXCLUSIVE MODE;

ALTER TABLE market_rule_version
  ADD COLUMN IF NOT EXISTS commission_rate numeric(8,6) NOT NULL DEFAULT 0.0003;
ALTER TABLE market_rule_version
  ADD COLUMN IF NOT EXISTS participation_cap numeric(6,4) NOT NULL DEFAULT 0.1;
ALTER TABLE market_rule_version
  ADD COLUMN IF NOT EXISTS impact_coef numeric(6,4) NOT NULL DEFAULT 0.05;
ALTER TABLE market_rule_version
  ADD COLUMN IF NOT EXISTS max_impact numeric(6,4) NOT NULL DEFAULT 0.02;
ALTER TABLE market_rule_version
  ADD COLUMN IF NOT EXISTS first_day_no_limit boolean NOT NULL DEFAULT true;

INSERT INTO market_rule_version (
  board, effective_from, price_limit_pct, stamp_tax_rate, transfer_fee_rate,
  min_commission, lot_size, t_plus, commission_rate, participation_cap,
  impact_coef, max_impact, first_day_no_limit
) VALUES
  ('sh_main', '2005-01-01', 0.1000, 0.003000, 0.000020, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sh_main', '2008-09-19', 0.1000, 0.001000, 0.000020, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sh_main', '2022-04-29', 0.1000, 0.001000, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sh_main', '2023-08-28', 0.1000, 0.000500, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sz_main', '2005-01-01', 0.1000, 0.003000, 0.000000, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sz_main', '2008-09-19', 0.1000, 0.001000, 0.000000, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sz_main', '2022-04-29', 0.1000, 0.001000, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('sz_main', '2023-08-28', 0.1000, 0.000500, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('gem',     '2009-10-30', 0.1000, 0.001000, 0.000000, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('gem',     '2020-08-24', 0.2000, 0.001000, 0.000000, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('gem',     '2022-04-29', 0.2000, 0.001000, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('gem',     '2023-08-28', 0.2000, 0.000500, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('star',    '2019-07-22', 0.2000, 0.001000, 0.000020, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('star',    '2022-04-29', 0.2000, 0.001000, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('star',    '2023-08-28', 0.2000, 0.000500, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('bse',     '2021-11-15', 0.3000, 0.001000, 0.000000, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('bse',     '2023-08-28', 0.3000, 0.000500, 0.000000, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('st',      '2005-01-01', 0.0500, 0.003000, 0.000020, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('st',      '2008-09-19', 0.0500, 0.001000, 0.000020, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('st',      '2022-04-29', 0.0500, 0.001000, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true),
  ('st',      '2023-08-28', 0.0500, 0.000500, 0.000010, 5, 100, 1, 0.000300, 0.1000, 0.0500, 0.0200, true)
ON CONFLICT (board, effective_from) DO UPDATE SET
  price_limit_pct   = EXCLUDED.price_limit_pct,
  stamp_tax_rate    = EXCLUDED.stamp_tax_rate,
  transfer_fee_rate = EXCLUDED.transfer_fee_rate,
  min_commission    = EXCLUDED.min_commission,
  lot_size          = EXCLUDED.lot_size,
  t_plus            = EXCLUDED.t_plus,
  commission_rate   = EXCLUDED.commission_rate,
  participation_cap = EXCLUDED.participation_cap,
  impact_coef       = EXCLUDED.impact_coef,
  max_impact        = EXCLUDED.max_impact,
  first_day_no_limit = EXCLUDED.first_day_no_limit;

COMMIT;
