-- 2026-11-29 模拟组合（P0）：
-- 每个启用策略一个组合，按 strategy_signal 的每日权重回放最近 90 个交易日，
-- 次日开盘撮合；净值 / 持仓 / 成交按日重算，保证幂等。

CREATE TABLE IF NOT EXISTS paper_portfolio (
  portfolio_id   bigserial PRIMARY KEY,
  strategy_id    integer NOT NULL REFERENCES strategy_config(strategy_id) ON DELETE CASCADE,
  name           varchar(128) NOT NULL,
  status         varchar(16) NOT NULL DEFAULT 'active',  -- active / retired
  initial_cash   numeric(16,2) NOT NULL DEFAULT 1000000,
  window_days    integer NOT NULL DEFAULT 90,
  start_date     date,
  end_date       date,
  params         jsonb NOT NULL DEFAULT '{}'::jsonb,
  metrics        jsonb,
  nav_updated_at timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (strategy_id)
);

CREATE TABLE IF NOT EXISTS paper_portfolio_nav (
  portfolio_id  bigint NOT NULL REFERENCES paper_portfolio(portfolio_id) ON DELETE CASCADE,
  trade_date    date NOT NULL,
  nav           numeric(18,4) NOT NULL,
  benchmark_nav numeric(18,4),
  cash          numeric(18,4),
  market_value  numeric(18,4),
  drawdown      numeric(10,6),
  PRIMARY KEY (portfolio_id, trade_date)
);

CREATE TABLE IF NOT EXISTS paper_portfolio_position (
  portfolio_id bigint NOT NULL REFERENCES paper_portfolio(portfolio_id) ON DELETE CASCADE,
  trade_date   date NOT NULL,
  symbol       varchar(16) NOT NULL,
  name         varchar(64),
  industry     varchar(64),
  quantity     integer NOT NULL,
  avg_cost     numeric(14,6),
  last_price   numeric(14,6),
  market_value numeric(18,4),
  weight       numeric(10,6),
  PRIMARY KEY (portfolio_id, trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS paper_portfolio_trade (
  id          bigserial PRIMARY KEY,
  portfolio_id bigint NOT NULL REFERENCES paper_portfolio(portfolio_id) ON DELETE CASCADE,
  signal_date date NOT NULL,
  trade_date  date NOT NULL,
  symbol      varchar(16) NOT NULL,
  side        varchar(4) NOT NULL,  -- buy / sell
  quantity    integer NOT NULL,
  price       numeric(14,6) NOT NULL,
  fee         numeric(14,4) NOT NULL DEFAULT 0,
  amount      numeric(18,4) NOT NULL DEFAULT 0,
  reason      varchar(16),      -- signal / rebalance / stop_loss / take_profit / max_holding
  cost        numeric(14,6),    -- 卖出时持仓均价
  pnl         numeric(18,2),    -- 卖出实现盈亏（扣卖出费用）
  holding_days integer          -- 卖出时持有交易日数
);

CREATE INDEX IF NOT EXISTS idx_paper_trade_portfolio_date
  ON paper_portfolio_trade (portfolio_id, trade_date DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_paper_nav_portfolio_date
  ON paper_portfolio_nav (portfolio_id, trade_date DESC);
