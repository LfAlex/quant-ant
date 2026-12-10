-- 2026-12-02 模拟组合成交明细补充退出原因与盈亏口径：
-- reason=signal/rebalance/stop_loss/take_profit/max_holding；
-- cost/pnl/holding_days 与回测报告个股交易口径一致（成本不含费用，pnl 扣卖出费用）。

ALTER TABLE paper_portfolio_trade
  ADD COLUMN IF NOT EXISTS reason varchar(16),
  ADD COLUMN IF NOT EXISTS cost numeric(14,6),
  ADD COLUMN IF NOT EXISTS pnl numeric(18,2),
  ADD COLUMN IF NOT EXISTS holding_days integer;
