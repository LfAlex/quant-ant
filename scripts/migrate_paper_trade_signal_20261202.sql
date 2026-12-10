-- 2026-12-02 模拟组合买入记录补充信号来源：
-- signal_reason 记录当日命中信号的原因（因子展示名，如「板块强度 / 龙头排名」）。

ALTER TABLE paper_portfolio_trade
  ADD COLUMN IF NOT EXISTS signal_reason text;
