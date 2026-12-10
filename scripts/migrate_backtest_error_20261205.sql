-- 票 84：回测失败原因留痕
ALTER TABLE backtest_run ADD COLUMN IF NOT EXISTS error text;
