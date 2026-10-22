-- 量化系统数据库 DDL（规格：doc/量化系统技术方案详细设计.md §5.5）
-- 幂等：可重复执行。运行方式：
--   PGPASSWORD=quant psql -h 127.0.0.1 -U quant -d quant -f scripts/bootstrap_db.sql
\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS stock (
  symbol       varchar(16) PRIMARY KEY,   -- 600000.SH 格式
  name         varchar(64) NOT NULL,
  exchange     varchar(4)  NOT NULL,      -- SH/SZ/BJ
  board        varchar(16) NOT NULL,      -- 主板/创业板/科创板/北交所
  list_date    date NOT NULL,
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS trade_calendar (
  cal_date  date PRIMARY KEY,
  is_open   boolean NOT NULL,
  pretrade_date date           -- 上一交易日
);

CREATE TABLE IF NOT EXISTS market_rule (
  market       varchar(4) PRIMARY KEY,    -- SH/SZ/BJ
  limit_ratio  numeric(6,4) NOT NULL,     -- 0.10/0.20/0.30
  board_ratio  jsonb,                     -- {"创业板":0.20, "科创板":0.20(注册制后), ...}
  commission_rate numeric(8,6) NOT NULL,  -- 佣金，默认 0.0003
  min_commission  numeric(10,2) NOT NULL, -- 最低 5 元
  stamp_tax_rate numeric(8,6) NOT NULL,   -- 卖方印花税 0.001（可配 0.0005）
  transfer_fee_rate numeric(8,6) NOT NULL,-- 过户费
  first_day_no_limit boolean NOT NULL DEFAULT true
);

CREATE TABLE IF NOT EXISTS corporate_event (
  id            bigserial PRIMARY KEY,
  symbol        varchar(16) REFERENCES stock(symbol),
  ex_date       date NOT NULL,
  event_type    varchar(16) NOT NULL,     -- cash_div/share_div/transfer/allotment
  cash_per_share  numeric(14,6) DEFAULT 0,
  share_ratio     numeric(14,6) DEFAULT 0, -- 每股送/转股数
  alloc_price     numeric(14,6),           -- 配股价
  alloc_ratio     numeric(14,6),           -- 配股比例
  announce_date date,
  source        varchar(16),              -- akshare/baostock
  UNIQUE (symbol, ex_date, event_type)
);

CREATE TABLE IF NOT EXISTS financial_report (
  id            bigserial PRIMARY KEY,
  symbol        varchar(16) REFERENCES stock(symbol),
  report_period varchar(10) NOT NULL,     -- 2024Q1/Q2/Q3/Q4
  announce_date date NOT NULL,
  avail_date    date NOT NULL,            -- PIT 可用日 = 公告日+1交易日
  revenue       numeric(20,2),
  net_profit    numeric(20,2),
  total_assets  numeric(20,2),
  total_liab    numeric(20,2),
  roe           numeric(12,6),
  yoy_profit    numeric(12,6),
  is_audited    boolean,
  source        varchar(16),
  UNIQUE (symbol, report_period, announce_date)
);

CREATE TABLE IF NOT EXISTS daily_valuation (
  symbol      varchar(16) REFERENCES stock(symbol),
  trade_date  date NOT NULL,
  pe_ttm      numeric(14,6),
  pb          numeric(14,6),
  source      varchar(16),
  PRIMARY KEY (symbol, trade_date)
);

CREATE TABLE IF NOT EXISTS sw_industry_map (
  symbol        varchar(16) REFERENCES stock(symbol),
  sw_code       varchar(16) NOT NULL,     -- 申万代码
  sw_name       varchar(32) NOT NULL,     -- 申万一级
  effective_date date NOT NULL,           -- 计入日期（历史映射）
  PRIMARY KEY (symbol, sw_code, effective_date)
);

CREATE TABLE IF NOT EXISTS board_snapshot (              -- 东财行业/概念快照，仅展示
  snap_date   date NOT NULL,
  board_type  varchar(8) NOT NULL,        -- industry/concept
  board_name  varchar(64) NOT NULL,
  symbol      varchar(16) NOT NULL,
  PRIMARY KEY (snap_date, board_type, board_name, symbol)
);

CREATE TABLE IF NOT EXISTS delisting_info (
  symbol       varchar(16) PRIMARY KEY REFERENCES stock(symbol),
  delist_date  date NOT NULL,
  last_price   numeric(14,6),
  is_rehab     boolean NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS factor_registry (
  factor_id    serial PRIMARY KEY,
  name         varchar(64) UNIQUE NOT NULL,
  category     varchar(16) NOT NULL,      -- tech/fundamental/capital/alt
  func_name    varchar(64) NOT NULL,      -- 函数式注册：quant.factor.factors.<func>
  params       jsonb NOT NULL DEFAULT '{}',
  preprocess   jsonb NOT NULL DEFAULT '[]',-- ["winsorize","zscore","neutralize_industry"...]
  version      integer NOT NULL DEFAULT 1,
  status       varchar(16) NOT NULL DEFAULT 'active',  -- active/review/retired
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS strategy_config (
  strategy_id  serial PRIMARY KEY,
  name         varchar(64) NOT NULL,
  version      integer NOT NULL,
  config       jsonb NOT NULL,            -- 完整 JSON 配置
  lineage      jsonb NOT NULL,            -- {data_snapshot_date, factor_versions:{}, params, seed}
  status       varchar(16) NOT NULL DEFAULT 'draft',
  created_at   timestamptz DEFAULT now(),
  UNIQUE (name, version)
);

CREATE TABLE IF NOT EXISTS strategy_signal (
  id           bigserial PRIMARY KEY,
  strategy_id  integer REFERENCES strategy_config(strategy_id),
  trade_date   date NOT NULL,             -- 信号日 T
  symbol       varchar(16) NOT NULL,
  score        numeric(12,6),
  weight       numeric(12,6),
  reason_codes jsonb,                     -- 入选原因标签（涨停/龙虎榜/情绪…）
  confirm_rules jsonb,                    -- 次日确认条件（P2）
  created_at   timestamptz DEFAULT now(),
  UNIQUE (strategy_id, trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS backtest_run (
  run_id       serial PRIMARY KEY,
  strategy_id  integer REFERENCES strategy_config(strategy_id),
  params       jsonb NOT NULL,
  status       varchar(16) NOT NULL,      -- pending/running/done/failed
  result_path  varchar(256),              -- parquet ref
  metrics      jsonb,
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS experiment_log (
  id           bigserial PRIMARY KEY,
  exp_type     varchar(32) NOT NULL,      -- factor_try/param_sweep/weight_change...
  payload      jsonb NOT NULL,
  metrics      jsonb,
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS manual_override_log (
  id           bigserial PRIMARY KEY,
  strategy_id  integer,
  trade_date   date,
  symbol       varchar(16),
  action       varchar(16),               -- add/drop/upweight/downweight
  reason_code  varchar(16) NOT NULL,
  created_at   timestamptz DEFAULT now()
);

-- 市场规则种子：三市场一等公民，撮合与费用统一读此表（北交所不特判）
INSERT INTO market_rule (market, limit_ratio, board_ratio, commission_rate, min_commission,
                         stamp_tax_rate, transfer_fee_rate, first_day_no_limit)
VALUES
  ('SH', 0.1000, '{"科创板": 0.20}'::jsonb, 0.000300, 5.00, 0.001000, 0.000020, true),
  ('SZ', 0.1000, '{"创业板": 0.20}'::jsonb, 0.000300, 5.00, 0.001000, 0.000020, true),
  ('BJ', 0.3000, '{}'::jsonb,              0.000300, 5.00, 0.001000, 0.000020, true)
ON CONFLICT (market) DO UPDATE SET
  limit_ratio        = EXCLUDED.limit_ratio,
  board_ratio        = EXCLUDED.board_ratio,
  commission_rate    = EXCLUDED.commission_rate,
  min_commission     = EXCLUDED.min_commission,
  stamp_tax_rate     = EXCLUDED.stamp_tax_rate,
  transfer_fee_rate  = EXCLUDED.transfer_fee_rate,
  first_day_no_limit = EXCLUDED.first_day_no_limit;

COMMIT;
