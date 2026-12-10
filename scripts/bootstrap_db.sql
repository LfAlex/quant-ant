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
  list_lunar   text,                      -- 上市日期对应农历
  bazi         jsonb,                     -- 上市日 09:00 四柱
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS stock_company_profile (
  symbol      varchar(16) PRIMARY KEY REFERENCES stock(symbol),
  payload     jsonb NOT NULL,
  source      text,
  fetched_at  timestamptz NOT NULL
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
  source        varchar(16),              -- 生效值取自哪个源（票 58：按优先级定，不按写入顺序）
  UNIQUE (symbol, ex_date, event_type)
);

-- 票 58：逐源事件台账。同一个 (symbol, ex_date, event_type) 每个源留一行，
-- 双源分歧从这里查得出来，而不是被 upsert 覆盖成「最后写它的是谁」。
CREATE TABLE IF NOT EXISTS corporate_event_source (
  symbol          varchar(16) REFERENCES stock(symbol),
  ex_date         date NOT NULL,
  event_type      varchar(16) NOT NULL,
  source          varchar(16) NOT NULL,    -- akshare/baostock
  cash_per_share  numeric(14,6) DEFAULT 0,
  share_ratio     numeric(14,6) DEFAULT 0,
  alloc_price     numeric(14,6),
  alloc_ratio     numeric(14,6),
  announce_date date,
  observed_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (symbol, ex_date, event_type, source)
);

CREATE INDEX IF NOT EXISTS corporate_event_source_symbol_idx
  ON corporate_event_source (symbol, ex_date);

-- 票 58：人工裁决台账。供应商分红表会整笔漏掉同日多方案中的一笔
-- （实测 603259.SH 2025-05-21 年度分红 0.98169 + 特别分红 0.35，akshare/baostock 都只给一笔），
-- 自动源抓不回来的值只能由裁决落库，且优先级压过观测、重抓不得翻案。
-- ex_date/event_type 非空 = 事件级裁决（该 key 的生效值）；两者为空 = 标的级裁决（确认无事件）。
CREATE TABLE IF NOT EXISTS corporate_event_ruling (
  id             bigserial PRIMARY KEY,
  symbol         varchar(16) NOT NULL REFERENCES stock(symbol),
  ex_date        date,
  event_type     varchar(16),
  action         varchar(24) NOT NULL,     -- effective_value/confirm_no_events/source_not_covered
  cash_per_share numeric(14,6),
  share_ratio    numeric(14,6),
  reason         text NOT NULL,
  evidence       text,                     -- 第三独立源出处（公告/巨潮/交易所）
  decided_at     timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS corporate_event_ruling_event_key
  ON corporate_event_ruling (symbol, ex_date, event_type)
  WHERE ex_date IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS corporate_event_ruling_symbol_key
  ON corporate_event_ruling (symbol)
  WHERE ex_date IS NULL;

-- 票 59：抓取尝试台账。票 58 的 `store_events` 只在有事件时写行，于是「两源都抓过、都返回空」
-- 与「压根没抓过」在库里长得一模一样——全市场 5,250 只零事件标的会被门禁全数报成待裁决，
-- 门禁在规模下失效而不是变严。每次 标的×源 的尝试都落一行，**返回 0 条也落**：
-- 空结果是「这个源确认该公司在这段区间没有此类事件」的证据，不是没有证据。
-- status: ok=有事件 / empty=抓成功但零事件 / failed=瞬时或接口失败 / banned=被限流封禁 /
--         not_covered=该源声明不覆盖这个标的（如 baostock 对北交所）
CREATE TABLE IF NOT EXISTS corporate_event_attempt (
  id           bigserial PRIMARY KEY,
  symbol       varchar(16) NOT NULL REFERENCES stock(symbol),
  source       varchar(16) NOT NULL,
  status       varchar(16) NOT NULL,
  event_rows   integer NOT NULL DEFAULT 0,
  start_date   date NOT NULL,            -- 本次请求区间：窄区间的 empty 不能冒充宽区间的确认
  end_date     date NOT NULL,
  duration_ms  integer,
  error        text,
  batch        varchar(64),              -- 分片/批次名，让一行能追溯到是哪一次实跑写的
  code_version varchar(96),
  attempted_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS corporate_event_attempt_latest_idx
  ON corporate_event_attempt (symbol, source, attempted_at DESC);
CREATE INDEX IF NOT EXISTS corporate_event_attempt_batch_idx
  ON corporate_event_attempt (batch, status);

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
  balance_source    varchar(24),           -- 资产负债表来源（与利润表 source 分开记）
  balance_fetched_at timestamptz,          -- 资产负债表抓取时间
  UNIQUE (symbol, report_period, announce_date)
);
ALTER TABLE financial_report ADD COLUMN IF NOT EXISTS balance_source varchar(24);
ALTER TABLE financial_report ADD COLUMN IF NOT EXISTS balance_fetched_at timestamptz;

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
  sw_code       varchar(16) NOT NULL,     -- 申万代码（二级）
  sw_name       varchar(32) NOT NULL,     -- 申万二级行业名（如「半导体」）
  parent_name   varchar(32),              -- 一级行业（如「电子」）
  source        varchar(16) NOT NULL DEFAULT 'sw',  -- sw / em
  effective_date date NOT NULL,           -- 计入日期（历史映射）
  PRIMARY KEY (symbol, sw_code, effective_date)
);

CREATE TABLE IF NOT EXISTS board_snapshot (              -- 东财行业/概念快照，仅展示
  snap_date   date NOT NULL,
  board_type  varchar(8) NOT NULL,        -- industry/concept
  board_name  varchar(64) NOT NULL,
  symbol      varchar(16) NOT NULL,
  board_code  varchar(16),                -- 东财板块代码 BK0xxx
  source      varchar(16) NOT NULL DEFAULT 'em',
  PRIMARY KEY (snap_date, board_type, board_name, symbol)
);

CREATE TABLE IF NOT EXISTS concept_member (             -- 概念板块成分（P2 龙头扩散）
  snap_date      date NOT NULL,
  concept_name   varchar(64) NOT NULL,
  symbol         varchar(16) NOT NULL,
  source         varchar(16),
  PRIMARY KEY (snap_date, concept_name, symbol)
);
CREATE INDEX IF NOT EXISTS idx_concept_member_symbol ON concept_member (symbol);

CREATE TABLE IF NOT EXISTS fund_flow (                  -- 主力资金流（东财口径，近 100 日）
  trade_date       date NOT NULL,
  symbol           varchar(16) NOT NULL,
  main_net_amount  numeric(20,2),          -- 主力净流入额（元）
  source           varchar(16),
  PRIMARY KEY (trade_date, symbol)
);
CREATE INDEX IF NOT EXISTS idx_fund_flow_symbol ON fund_flow (symbol);

CREATE TABLE IF NOT EXISTS ingest_channel_state (       -- 数据渠道健康状态（冷却期内跳过抓取）
  channel        varchar(64) PRIMARY KEY,
  cooldown_until timestamptz,
  reason         text,
  updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS etf_share_daily (
  trade_date      date NOT NULL,
  symbol          varchar(16) NOT NULL,
  name            varchar(64) NOT NULL,
  shares          numeric(24,4) NOT NULL,
  reference_price numeric(18,6),
  source          varchar(32),
  PRIMARY KEY (trade_date, symbol)
);

CREATE TABLE IF NOT EXISTS delisting_info (
  symbol       varchar(16) PRIMARY KEY REFERENCES stock(symbol),
  delist_date  date NOT NULL,
  last_price   numeric(14,6),
  is_rehab     boolean NOT NULL DEFAULT false
);

CREATE TABLE IF NOT EXISTS margin_trading_detail (
  trade_date    date NOT NULL,
  symbol        varchar(16) NOT NULL,
  margin_buy    numeric(20,2),             -- 融资买入额
  margin_repay  numeric(20,2),             -- 融资偿还额
  margin_bal    numeric(20,2),             -- 融资余额
  short_sell    numeric(20,2),             -- 融券卖出量
  short_repay   numeric(20,2),             -- 融券偿还量
  short_bal     numeric(20,2),             -- 融券余额
  source        varchar(16),
  PRIMARY KEY (trade_date, symbol)
);

-- 同一股票同一交易日可能命中多张榜（日换手 / 连续三日累计等），按
-- (trade_date, symbol, reason) 区分；reason_scope 供聚合时选择单日代表榜。
CREATE TABLE IF NOT EXISTS top_traders (
  trade_date    date NOT NULL,
  symbol        varchar(16) NOT NULL,
  reason        varchar(64) NOT NULL DEFAULT '',  -- 上榜原因
  seat_name     varchar(128) NOT NULL,            -- 席位名称
  buy_amount    numeric(20,2),                    -- 买入额
  sell_amount   numeric(20,2),                    -- 卖出额
  net_amount    numeric(20,2),                    -- 净买额
  reason_scope  varchar(16) NOT NULL DEFAULT '单日',
  source        varchar(16),
  PRIMARY KEY (trade_date, symbol, reason, seat_name)
);

-- 席位明细历史补采断点：只在补采台账里记录进度，不改写 top_traders 汇总行。
CREATE TABLE IF NOT EXISTS lhb_seat_backfill (
  trade_date  date NOT NULL,
  symbol      varchar(16) NOT NULL,
  status      varchar(16) NOT NULL,        -- done / no_seat / error
  seat_count  integer NOT NULL DEFAULT 0,
  attempts    integer NOT NULL DEFAULT 0,
  last_error  text,
  updated_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trade_date, symbol),
  CONSTRAINT lhb_seat_backfill_status_check
    CHECK (status IN ('done', 'no_seat', 'error'))
);

CREATE INDEX IF NOT EXISTS idx_lhb_seat_backfill_status
  ON lhb_seat_backfill (status);

CREATE TABLE IF NOT EXISTS alt_data_coverage (
  trade_date    date NOT NULL,
  channel       varchar(32) NOT NULL,
  row_count     integer NOT NULL CHECK (row_count >= 0),
  fetched_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trade_date, channel),
  CONSTRAINT alt_data_coverage_channel_check
    CHECK (channel IN ('limit_pool', 'top_traders', 'margin'))
);

CREATE TABLE IF NOT EXISTS limit_pool (
  trade_date    date NOT NULL,
  symbol        varchar(16) NOT NULL,
  pool_type     varchar(8) NOT NULL,       -- zt(涨停)/zb(炸板)
  first_time    time,                      -- 首次涨停时间
  last_time     time,                      -- 最后涨停时间
  open_count    integer DEFAULT 0,         -- 开板次数（炸板次数）
  seal_amount   numeric(20,2),             -- 封单金额
  seal_rate     numeric(10,6),             -- 封单率 = 封单额/流通市值
  consec_boards integer DEFAULT 1,         -- 连板高度
  turnover_rate numeric(10,6),             -- 换手率
  amount        numeric(20,2),             -- 成交额
  circ_mv       numeric(20,2),             -- 流通市值
  source        varchar(16),
  PRIMARY KEY (trade_date, symbol, pool_type)
);

CREATE TABLE IF NOT EXISTS stock_status (
  symbol        varchar(16) NOT NULL,
  trade_date    date NOT NULL,
  tradestatus   smallint,                  -- 1=正常交易, 0=停牌
  is_st         smallint,                  -- 1=ST, 0=非ST
  source        varchar(16),               -- baostock/akshare
  PRIMARY KEY (symbol, trade_date)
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

ALTER TABLE factor_registry ADD COLUMN IF NOT EXISTS pinned boolean NOT NULL DEFAULT false;
ALTER TABLE factor_registry ADD COLUMN IF NOT EXISTS pin_reason text;
-- 因子定义元数据（definition/unit/source/coverage_class…）落库，便于运维不导 Python 也能查上限归因
ALTER TABLE factor_registry ADD COLUMN IF NOT EXISTS metadata jsonb NOT NULL DEFAULT '{}';
ALTER TABLE factor_registry ADD COLUMN IF NOT EXISTS display_name varchar(128) NOT NULL DEFAULT '';
ALTER TABLE factor_registry ADD COLUMN IF NOT EXISTS description text NOT NULL DEFAULT '';
ALTER TABLE factor_registry ADD COLUMN IF NOT EXISTS source_type varchar(16) NOT NULL DEFAULT 'system';
ALTER TABLE factor_registry DROP CONSTRAINT IF EXISTS factor_registry_source_type_check;
ALTER TABLE factor_registry ADD CONSTRAINT factor_registry_source_type_check
  CHECK (source_type IN ('manual', 'system'));

CREATE TABLE IF NOT EXISTS factor_lineage (
  lineage_id        serial PRIMARY KEY,
  factor_name       varchar(64) NOT NULL,
  factor_version    integer NOT NULL,
  data_snapshot_date date NOT NULL,
  preprocess_params jsonb NOT NULL DEFAULT '{}',
  compute_params    jsonb NOT NULL DEFAULT '{}',
  input_hash        varchar(64) NOT NULL DEFAULT '',
  output_hash       varchar(64) NOT NULL DEFAULT '',
  created_at        timestamptz DEFAULT now(),
  UNIQUE (factor_name, data_snapshot_date)
);

CREATE TABLE IF NOT EXISTS data_correction_log (
  correction_id      serial PRIMARY KEY,
  factor_name        varchar(64) NOT NULL,
  correction_date    date NOT NULL,
  affected_start_date date NOT NULL,
  affected_end_date  date NOT NULL,
  correction_type    varchar(32) NOT NULL,  -- data_change/adjust_event/recalculation
  old_version        integer NOT NULL,
  new_version        integer NOT NULL,
  reason             text,
  created_at         timestamptz DEFAULT now()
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

-- 同名策略只能有一个 active 版本（下游按名字取配置，多版本并行会让信号漂移）
CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_config_active_name
  ON strategy_config (name)
  WHERE status = 'active';

CREATE TABLE IF NOT EXISTS strategy_signal (
  id           bigserial PRIMARY KEY,
  strategy_id  integer REFERENCES strategy_config(strategy_id),
  trade_date   date NOT NULL,             -- 信号日 T
  symbol       varchar(16) NOT NULL,
  score        numeric(12,6),
  weight       numeric(12,6),
  reason_codes jsonb,                     -- 入选原因标签（涨停/龙虎榜/情绪…）
  factor_contributions jsonb,             -- 各因子对该票的贡献（w·norm(f)）
  confirm_rules jsonb,                    -- 次日确认条件（P2）
  entry_date           date,              -- T+1 可买日（一字板顺延后的实际成本日）
  entry_price          numeric(14,6),     -- 可买日开盘价（原始价）
  entry_deferred_days  integer,           -- 相对 T+1 的顺延交易日数
  hit_summary          jsonb,             -- 各持有窗事后结果（详细设计 §12）
  hit_updated_at       timestamptz,       -- 最近回填时间
  created_at   timestamptz DEFAULT now(),
  UNIQUE (strategy_id, trade_date, symbol)
);

-- 旧库补列（票 18 引入）
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS factor_contributions jsonb;
-- 旧库补列（票 22 引入：事后胜率扩展字段）
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS entry_date date;
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS entry_price numeric(14,6);
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS entry_deferred_days integer;
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS hit_summary jsonb;
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS hit_updated_at timestamptz;

CREATE TABLE IF NOT EXISTS backtest_run (
  run_id       serial PRIMARY KEY,
  strategy_id  integer REFERENCES strategy_config(strategy_id),
  params       jsonb NOT NULL,
  status       varchar(16) NOT NULL,      -- pending/running/done/failed
  result_path  varchar(256),              -- parquet ref
  metrics      jsonb,
  error        text,
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS pipeline_run (
  run_id              bigserial PRIMARY KEY,
  trade_date          date NOT NULL,
  data_snapshot_date  date NOT NULL,
  mode                varchar(16) NOT NULL DEFAULT 'manual',  -- manual/scheduled
  status              varchar(16) NOT NULL,                   -- running/done/degraded/failed
  steps               jsonb NOT NULL DEFAULT '[]'::jsonb,     -- 8 步逐步结果
  error               text,
  started_at          timestamptz NOT NULL DEFAULT now(),
  finished_at         timestamptz,
  UNIQUE (trade_date, data_snapshot_date)
);
CREATE INDEX IF NOT EXISTS idx_pipeline_run_trade_date ON pipeline_run (trade_date);

CREATE TABLE IF NOT EXISTS task_definition (
  definition_id      bigserial PRIMARY KEY,
  name               varchar(160) NOT NULL CHECK (btrim(name) <> ''),
  kind               varchar(32) NOT NULL,
  params             jsonb NOT NULL DEFAULT '{}'::jsonb,
  schedule_type      varchar(16) NOT NULL,
  run_at             timestamptz,
  schedule_time      time,
  date_offset        integer NOT NULL DEFAULT 0,
  date_rule          varchar(24) NOT NULL DEFAULT 'trading_day',
  fixed_date         date,
  weekdays           jsonb NOT NULL DEFAULT '[]'::jsonb,
  month_day          integer,
  auto_retry_limit   integer NOT NULL DEFAULT 0,
  auto_retry_interval_seconds integer NOT NULL DEFAULT 300,
  enabled            boolean NOT NULL DEFAULT true,
  next_run_at        timestamptz,
  last_error         text,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT task_definition_kind_check CHECK (kind IN
    ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest', 'board_refresh', 'index_refresh', 'social_ingest', 'social_watch', 'walk_forward')),
  CONSTRAINT task_definition_schedule_check CHECK
    (schedule_type IN ('now', 'once', 'daily', 'weekly', 'monthly')),
  CONSTRAINT task_definition_periodic_kind_check CHECK
    (schedule_type NOT IN ('daily', 'weekly', 'monthly') OR kind <> 'strategy_backtest')
);
CREATE INDEX IF NOT EXISTS idx_task_definition_due
  ON task_definition(next_run_at, definition_id) WHERE enabled AND next_run_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS task_definition_dependency (
  definition_id            bigint NOT NULL REFERENCES task_definition(definition_id) ON DELETE CASCADE,
  dependency_definition_id bigint NOT NULL REFERENCES task_definition(definition_id),
  PRIMARY KEY (definition_id, dependency_definition_id)
);
CREATE INDEX IF NOT EXISTS idx_task_definition_dependency
  ON task_definition_dependency(dependency_definition_id, definition_id);

CREATE TABLE IF NOT EXISTS task_run (
  task_id             bigserial PRIMARY KEY,
  name                varchar(160) NOT NULL,
  kind                varchar(32) NOT NULL,
  template            varchar(32) NOT NULL,
  status              varchar(16) NOT NULL DEFAULT 'queued',
  params              jsonb NOT NULL DEFAULT '{}'::jsonb,
  progress_current    integer NOT NULL DEFAULT 0 CHECK (progress_current >= 0),
  progress_total      integer CHECK (progress_total IS NULL OR progress_total >= 0),
  result              jsonb,
  error               text,
  source_type         varchar(32),
  source_id           varchar(64),
  parent_task_id      bigint REFERENCES task_run(task_id) ON DELETE SET NULL,
  cancel_requested_at timestamptz,
  run_at              timestamptz NOT NULL DEFAULT now(),
  idempotency_key     varchar(128),
  definition_id       bigint REFERENCES task_definition(definition_id) ON DELETE SET NULL,
  occurrence_key      varchar(160),
  auto_retry_limit    integer NOT NULL DEFAULT 0,
  auto_retry_interval_seconds integer NOT NULL DEFAULT 300,
  retry_root_task_id  bigint REFERENCES task_run(task_id) ON DELETE SET NULL,
  retry_attempt       integer NOT NULL DEFAULT 0,
  next_retry_at       timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  started_at          timestamptz,
  finished_at         timestamptz,
  updated_at          timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT task_run_kind_check CHECK (kind IN
    ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest', 'board_refresh', 'index_refresh', 'social_ingest', 'social_watch', 'walk_forward')),
  CONSTRAINT task_run_status_check CHECK (status IN
    ('queued', 'paused', 'running', 'succeeded', 'failed', 'cancelling', 'cancelled', 'abandoned')),
  UNIQUE (source_type, source_id)
);
CREATE INDEX IF NOT EXISTS idx_task_run_created_at ON task_run(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_run_status ON task_run(status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_task_run_idempotency_key
  ON task_run(idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_run_due ON task_run(run_at, task_id) WHERE status = 'queued';
CREATE UNIQUE INDEX IF NOT EXISTS uq_task_run_definition_occurrence
  ON task_run(definition_id, occurrence_key)
  WHERE definition_id IS NOT NULL AND occurrence_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_task_run_definition ON task_run(definition_id, task_id DESC);
CREATE INDEX IF NOT EXISTS idx_task_run_retry_due
  ON task_run(next_retry_at, task_id)
  WHERE status = 'failed' AND next_retry_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS task_run_dependency (
  task_id                  bigint NOT NULL REFERENCES task_run(task_id) ON DELETE CASCADE,
  dependency_definition_id bigint NOT NULL,
  PRIMARY KEY (task_id, dependency_definition_id)
);
CREATE INDEX IF NOT EXISTS idx_task_run_dependency
  ON task_run_dependency(dependency_definition_id, task_id);

CREATE TABLE IF NOT EXISTS task_work_item (
  work_item_id   bigserial PRIMARY KEY,
  task_id        bigint NOT NULL REFERENCES task_run(task_id) ON DELETE CASCADE,
  unit_key       varchar(192) NOT NULL,
  channel        varchar(32) NOT NULL,
  status         varchar(16) NOT NULL DEFAULT 'queued',
  row_count      integer,
  result         jsonb NOT NULL DEFAULT '{}'::jsonb,
  error          text,
  source_task_id bigint REFERENCES task_run(task_id) ON DELETE SET NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  started_at     timestamptz,
  finished_at    timestamptz,
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (task_id, unit_key),
  CONSTRAINT task_work_item_status_check CHECK (status IN
    ('queued', 'running', 'succeeded', 'failed', 'skipped', 'cancelled'))
);
CREATE INDEX IF NOT EXISTS idx_task_work_item_task ON task_work_item(task_id, work_item_id);

CREATE TABLE IF NOT EXISTS task_log (
  log_id      bigserial PRIMARY KEY,
  task_id     bigint NOT NULL REFERENCES task_run(task_id) ON DELETE CASCADE,
  level       varchar(16) NOT NULL DEFAULT 'info',
  message     text NOT NULL,
  detail      jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_task_log_task_id ON task_log(task_id, log_id);

CREATE TABLE IF NOT EXISTS experiment_log (
  id           bigserial PRIMARY KEY,
  exp_type     varchar(32) NOT NULL,      -- pipeline_run/backtest_run/factor_try/param_sweep...
  run_key      varchar(128),              -- 幂等键：流水线/回测重跑不重复登记
  payload      jsonb NOT NULL,
  metrics      jsonb,
  created_at   timestamptz DEFAULT now()
);
ALTER TABLE experiment_log ADD COLUMN IF NOT EXISTS run_key varchar(128);
CREATE UNIQUE INDEX IF NOT EXISTS uq_experiment_log_run_key ON experiment_log (run_key);

CREATE TABLE IF NOT EXISTS factor_lifecycle_log (
  id           bigserial PRIMARY KEY,
  factor_name  varchar(64) NOT NULL,
  as_of        date NOT NULL,
  from_status  varchar(16) NOT NULL,
  to_status    varchar(16) NOT NULL,
  action       varchar(16) NOT NULL,      -- hold/review/retire/skip/pin/unpin/downweight/remove
  strategy_id  integer REFERENCES strategy_config(strategy_id),
  old_weight   numeric(10,6),
  new_weight   numeric(10,6),
  metrics      jsonb NOT NULL DEFAULT '{}'::jsonb,
  reason       text,
  pinned       boolean NOT NULL DEFAULT false,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_factor_lifecycle_factor
  ON factor_lifecycle_log (factor_name, as_of DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_factor_lifecycle_event
  ON factor_lifecycle_log (factor_name, as_of, action, COALESCE(strategy_id, 0));

CREATE TABLE IF NOT EXISTS manual_override_log (
  id           bigserial PRIMARY KEY,
  strategy_id  integer,
  trade_date   date,
  symbol       varchar(16),
  action       varchar(16),               -- add/drop/upweight/downweight
  reason_code  varchar(16) NOT NULL,
  created_at   timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS next_day_confirm (
  trade_date        date NOT NULL,        -- 信号日 T
  strategy_id       integer NOT NULL REFERENCES strategy_config(strategy_id),
  symbol            varchar(16) NOT NULL,
  candidate_reason  jsonb NOT NULL DEFAULT '[]'::jsonb,  -- 入选原因标签
  conditions        jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 次日确认阈值（来自历史统计）
  stats             jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 条件历史胜率与样本量 n
  realized          jsonb,                               -- T+1 收盘回填：gap/量比/收益/是否通过
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trade_date, strategy_id, symbol)
);
CREATE INDEX IF NOT EXISTS idx_next_day_confirm_strategy
  ON next_day_confirm (strategy_id, trade_date);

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

-- 交易 OMS（票 43）：订单当前状态 + 全量状态迁移审计（含被拒绝的非法迁移）
CREATE TABLE IF NOT EXISTS trading_order (
  order_id           varchar(64) PRIMARY KEY,
  symbol             varchar(16) NOT NULL,
  side               varchar(8) NOT NULL CHECK (side IN ('buy', 'sell')),
  quantity           integer NOT NULL CHECK (quantity > 0),
  price              numeric(18,4),
  state              varchar(16) NOT NULL CHECK (
    state IN ('PendingNew', 'New', 'PartiallyFilled', 'Filled', 'Rejected', 'Canceled')
  ),
  filled_quantity    integer NOT NULL DEFAULT 0 CHECK (filled_quantity >= 0),
  avg_price          numeric(18,6),
  reject_reason      text,
  timeout_alerted_at timestamptz,
  created_at         timestamptz NOT NULL,
  updated_at         timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trading_order_state
  ON trading_order (state, updated_at);

CREATE TABLE IF NOT EXISTS trading_order_transition (
  id           bigserial PRIMARY KEY,
  order_id     varchar(64) NOT NULL REFERENCES trading_order(order_id) ON DELETE CASCADE,
  from_state   varchar(16),
  to_state     varchar(16) NOT NULL,
  accepted     boolean NOT NULL,
  reason       text,
  occurred_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_trading_order_transition_order
  ON trading_order_transition (order_id, id);

-- 交易成本分析（票 44）：每笔订单一条，缺失字段保持 NULL，不补零
CREATE TABLE IF NOT EXISTS tca_record (
  id                 bigserial PRIMARY KEY,
  order_id           varchar(64) NOT NULL,
  trade_date         date NOT NULL,
  strategy_id        integer REFERENCES strategy_config(strategy_id),
  symbol             varchar(16) NOT NULL,
  side               varchar(8) NOT NULL CHECK (side IN ('buy', 'sell')),
  source             varchar(16) NOT NULL CHECK (source IN ('paper', 'live', 'replay')),
  benchmark_kind     varchar(24) NOT NULL,
  planned_price      numeric(18,6) NOT NULL CHECK (planned_price > 0),
  avg_fill_price     numeric(18,6),
  order_quantity     integer NOT NULL CHECK (order_quantity > 0),
  filled_quantity    integer NOT NULL DEFAULT 0 CHECK (filled_quantity >= 0),
  slippage           numeric(14,10),      -- 正数 = 不利成本（买贵/卖便宜）
  latency_ms         numeric(14,3),
  participation_rate numeric(14,10),      -- filled_quantity / 市场成交量
  market_state       varchar(24),
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tca_record_order
  ON tca_record (order_id, source);
CREATE INDEX IF NOT EXISTS idx_tca_record_date_source
  ON tca_record (trade_date, source);

-- 盘中确认审计（票 46）：每个标的每日每模式一条最终判定，含输入快照与规则检查
CREATE TABLE IF NOT EXISTS confirm_event (
  event_id     bigserial PRIMARY KEY,
  signal_date  date NOT NULL,              -- T 日（条件表来源）
  trade_date   date NOT NULL,              -- T+1 观察日
  strategy_id  integer NOT NULL REFERENCES strategy_config(strategy_id),
  symbol       varchar(16) NOT NULL,
  mode         varchar(8) NOT NULL CHECK (mode IN ('replay', 'live')),
  decision     varchar(16) NOT NULL CHECK (decision IN ('confirmed', 'abandoned')),
  rule         varchar(32) NOT NULL,       -- 触发判定的规则
  observed_at  timestamptz NOT NULL,
  snapshot     jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 判定时点的盘中累计指标
  checks       jsonb NOT NULL DEFAULT '{}'::jsonb,  -- 每条规则 observed/threshold/passed
  reason       text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trade_date, strategy_id, symbol, mode)
);
CREATE INDEX IF NOT EXISTS idx_confirm_event_signal
  ON confirm_event (signal_date, strategy_id);

-- 通知投递留痕与去重（票 60）：同一 (kind, dedupe_key) 只投递一次
CREATE TABLE IF NOT EXISTS notify_log (
  id          bigserial PRIMARY KEY,
  kind        varchar(24) NOT NULL,        -- report/alert/system_error
  dedupe_key  varchar(128) NOT NULL,       -- trade_date + 内容 hash / 事件 key
  channels    jsonb NOT NULL DEFAULT '[]'::jsonb,
  results     jsonb NOT NULL DEFAULT '[]'::jsonb,  -- [{"channel","ok","detail","latency_ms"}]
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, dedupe_key)
);

-- 决策仪表盘（票 61）：一交易日一行，content_hash 不变则不刷新 generated_at
CREATE TABLE IF NOT EXISTS decision_report (
  trade_date   date PRIMARY KEY,
  payload      jsonb NOT NULL,
  content_hash varchar(64) NOT NULL,
  code_version varchar(64),
  generated_at timestamptz NOT NULL DEFAULT now()
);

-- 决策报告历史快照：内容变化时保留旧版本，最新版本仍写 decision_report
CREATE TABLE IF NOT EXISTS decision_report_history (
  history_id   bigserial PRIMARY KEY,
  trade_date   date NOT NULL,
  payload      jsonb NOT NULL,
  content_hash varchar(64) NOT NULL,
  code_version varchar(64),
  generated_at timestamptz NOT NULL,
  saved_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trade_date, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_decision_history_date
  ON decision_report_history (trade_date DESC, saved_at DESC);

-- 新闻/公告层（票 62）：PIT 以 published_at 为准，跨源按 dedupe_hash 唯一
CREATE TABLE IF NOT EXISTS news_item (
  news_id      bigserial PRIMARY KEY,
  symbol       varchar(16),              -- NULL = 市场级新闻
  kind         varchar(16) NOT NULL,     -- news/announcement
  provider     varchar(24) NOT NULL,     -- serpapi/searxng/bocha/tavily
  source       varchar(64),              -- 媒体/交易所名
  title        text NOT NULL,
  summary      text,
  url          text,
  published_at timestamptz NOT NULL,     -- 数据自身时间（PIT 依据）
  fetched_at   timestamptz NOT NULL DEFAULT now(),
  dedupe_hash  varchar(64) NOT NULL,     -- sha256(规范化 URL) 或 sha256(title|published_at)
  raw          jsonb NOT NULL DEFAULT '{}'::jsonb,
  code_version varchar(64),
  UNIQUE (dedupe_hash)
);
CREATE INDEX IF NOT EXISTS idx_news_symbol_pub ON news_item (symbol, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_news_pub ON news_item (published_at DESC);

-- 新闻抓取尝试台账（票 59 口径）：empty 与 failed 必须能区分，且同日同源重跑覆盖同一行
CREATE TABLE IF NOT EXISTS news_fetch_attempt (
  id           bigserial PRIMARY KEY,
  scope        varchar(16) NOT NULL,     -- symbol/market
  symbol       varchar(16),              -- scope=market 时为空
  provider     varchar(24) NOT NULL,
  status       varchar(16) NOT NULL,     -- ok/empty/failed/skipped
  item_rows    integer NOT NULL DEFAULT 0,
  since_ts     timestamptz,
  until_ts     timestamptz,
  duration_ms  integer,
  error        text,
  batch        varchar(64),
  code_version varchar(64),
  attempted_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_news_attempt_key
  ON news_fetch_attempt (scope, coalesce(symbol, ''), provider, until_ts);

-- LLM 主导分析（票 64）：展示/复盘层，永不进入信号/回测/交易路径
CREATE TABLE IF NOT EXISTS llm_analysis (
  analysis_id   bigserial PRIMARY KEY,
  trade_date    date NOT NULL,
  symbol        varchar(16) NOT NULL,
  model         varchar(64) NOT NULL,
  prompt_hash   varchar(64) NOT NULL,
  evidence_hash varchar(64) NOT NULL,
  status        varchar(16) NOT NULL,   -- ok/schema_error/llm_error/fallback/disabled
  conclusion    jsonb,
  claims        jsonb NOT NULL DEFAULT '[]'::jsonb,
  citations     jsonb NOT NULL DEFAULT '[]'::jsonb,
  error         text,
  latency_ms    integer,
  prompt_tokens integer,
  completion_tokens integer,
  code_version  varchar(64),
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trade_date, symbol, model, evidence_hash)
);

CREATE TABLE IF NOT EXISTS llm_claim_check (
  check_id    bigserial PRIMARY KEY,
  analysis_id bigint NOT NULL REFERENCES llm_analysis(analysis_id) ON DELETE CASCADE,
  claim_path  varchar(64) NOT NULL,     -- trend / levels.stop / risks[0] ...
  cited_key   text NOT NULL,            -- table.column@symbol#date
  expected    jsonb,
  actual      jsonb,
  verdict     varchar(16) NOT NULL,     -- pass/mismatch/not_found/unsupported
  detail      text,
  checked_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS llm_outcome_check (
  check_id       bigserial PRIMARY KEY,
  analysis_id    bigint NOT NULL REFERENCES llm_analysis(analysis_id) ON DELETE CASCADE,
  horizon_days   integer NOT NULL,
  base_close     numeric(14,6),
  realized_close numeric(14,6),
  realized_return numeric(12,8),
  verdict        varchar(16) NOT NULL,  -- hit/miss/flat/unavailable
  checked_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (analysis_id, horizon_days)
);

-- Agent 策略问股（票 65）：只读工具 + 会话留痕，默认关闭
CREATE TABLE IF NOT EXISTS agent_session (
  session_id  uuid PRIMARY KEY,
  title       varchar(120),
  model       varchar(64) NOT NULL,
  status      varchar(16) NOT NULL DEFAULT 'open',  -- open/closed
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_turn (
  turn_id     bigserial PRIMARY KEY,
  session_id  uuid NOT NULL REFERENCES agent_session(session_id) ON DELETE CASCADE,
  role        varchar(12) NOT NULL,     -- user/assistant/tool
  content     text,
  tool_name   varchar(48),
  tool_args   jsonb,
  tool_result jsonb,
  source_refs jsonb NOT NULL DEFAULT '[]'::jsonb,
  latency_ms  integer,
  tokens      integer,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_agent_turn_session ON agent_turn (session_id, turn_id);

-- 自选股（票 66）：单实例偏好表，只存代码与备注；聚合内容实时读其它表
CREATE TABLE IF NOT EXISTS watchlist_group (
  group_id    bigserial PRIMARY KEY,
  name        varchar(64) NOT NULL UNIQUE,
  is_default  boolean NOT NULL DEFAULT false,
  created_at  timestamptz NOT NULL DEFAULT now()
);
INSERT INTO watchlist_group (name, is_default) VALUES ('默认分组', true)
ON CONFLICT (name) DO NOTHING;

CREATE TABLE IF NOT EXISTS watchlist_item (
  group_id    bigint NOT NULL REFERENCES watchlist_group(group_id) ON DELETE CASCADE,
  symbol      varchar(16) REFERENCES stock(symbol),
  note        varchar(200),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (group_id, symbol)
);
CREATE INDEX IF NOT EXISTS idx_watchlist_item_symbol ON watchlist_item(symbol);

-- K 线双盲训练：完整快照只在服务端保存，API 按 current_index 投影可见前缀。
CREATE TABLE IF NOT EXISTS kline_training_session (
  session_id          uuid PRIMARY KEY,
  status              varchar(16) NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'finished')),
  owner_key           varchar(64) NOT NULL DEFAULT 'local',
  snapshot            jsonb NOT NULL,
  config              jsonb NOT NULL,
  current_index       integer NOT NULL,
  minute_cursor       integer,
  revision            bigint NOT NULL DEFAULT 0,
  cash                numeric(20,6) NOT NULL,
  quantity            integer NOT NULL DEFAULT 0 CHECK (quantity >= 0),
  open_round_trip     jsonb,
  closed_round_trips  jsonb NOT NULL DEFAULT '[]'::jsonb,
  equity_curve        jsonb NOT NULL DEFAULT '[]'::jsonb,
  result              jsonb,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  finished_at         timestamptz
);
CREATE INDEX IF NOT EXISTS idx_kline_training_session_history
  ON kline_training_session(created_at DESC, session_id);
CREATE INDEX IF NOT EXISTS idx_kline_training_session_status
  ON kline_training_session(status, created_at DESC);

CREATE TABLE IF NOT EXISTS kline_training_action (
  action_id           bigserial PRIMARY KEY,
  session_id          uuid NOT NULL REFERENCES kline_training_session(session_id) ON DELETE CASCADE,
  action_seq          integer NOT NULL,
  decision_index      integer NOT NULL,
  revealed_index      integer NOT NULL,
  action              varchar(8) NOT NULL CHECK (action IN ('buy', 'sell', 'hold')),
  price               numeric(18,6),
  quantity            integer NOT NULL DEFAULT 0,
  commission          numeric(18,6) NOT NULL DEFAULT 0,
  stamp_tax           numeric(18,6) NOT NULL DEFAULT 0,
  transfer_fee        numeric(18,6) NOT NULL DEFAULT 0,
  total_fee           numeric(18,6) NOT NULL DEFAULT 0,
  cash_after          numeric(20,6) NOT NULL,
  quantity_after      integer NOT NULL,
  equity_after        numeric(20,6) NOT NULL,
  forced              boolean NOT NULL DEFAULT false,
  price_source        varchar(8) CHECK (price_source IN ('open', 'close')),
  period              varchar(8) CHECK (period IN ('day', 'week', 'month', 'intraday', '5', '10', '15', '30', '60')),
  decision_minute_cursor  integer,
  execution_index     integer,
  execution_minute_cursor integer,
  revealed_minute_cursor  integer,
  created_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (session_id, action_seq)
);

-- K 线画线：个股按 标的|周期|复权，训练按 会话|周期；两类 scope_type 互不读取。
CREATE TABLE IF NOT EXISTS kline_drawing (
  drawing_id  bigserial PRIMARY KEY,
  owner_key   varchar(64) NOT NULL,
  scope_type  varchar(16) NOT NULL,
  scope_key   varchar(200) NOT NULL,
  drawings    jsonb NOT NULL DEFAULT '[]'::jsonb,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT kline_drawing_scope_uniq UNIQUE (owner_key, scope_type, scope_key)
);
CREATE INDEX IF NOT EXISTS idx_kline_drawing_scope
  ON kline_drawing(scope_type, scope_key);

-- 跨局生涯账户：每局结束按净收益率结算，账本保留重置前后余额。
CREATE TABLE IF NOT EXISTS kline_training_career_account (
  owner_key          varchar(64) PRIMARY KEY,
  balance            numeric(30,12) NOT NULL DEFAULT 10000 CHECK (balance >= 0),
  cycle_no           bigint NOT NULL DEFAULT 1 CHECK (cycle_no > 0),
  loss_count         integer NOT NULL DEFAULT 0 CHECK (loss_count >= 0),
  bankruptcy_count   integer NOT NULL DEFAULT 0 CHECK (bankruptcy_count >= 0),
  windfall_count     integer NOT NULL DEFAULT 0 CHECK (windfall_count >= 0),
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);
INSERT INTO kline_training_career_account (owner_key)
VALUES ('local')
ON CONFLICT (owner_key) DO NOTHING;

CREATE TABLE IF NOT EXISTS kline_training_career_settlement (
  settlement_id       bigserial PRIMARY KEY,
  session_id          uuid NOT NULL UNIQUE
                      REFERENCES kline_training_session(session_id) ON DELETE RESTRICT,
  owner_key           varchar(64) NOT NULL
                      REFERENCES kline_training_career_account(owner_key) ON DELETE RESTRICT,
  cycle_no            bigint NOT NULL CHECK (cycle_no > 0),
  training_return_pct numeric(30,12) NOT NULL,
  balance_before      numeric(30,12) NOT NULL CHECK (balance_before >= 0),
  settled_balance     numeric(30,12) NOT NULL CHECK (settled_balance >= 0),
  balance_after       numeric(30,12) NOT NULL CHECK (balance_after >= 0),
  reset_reason        varchar(16) CHECK (reset_reason IN ('bankruptcy', 'windfall')),
  settled_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_kline_training_career_ledger
  ON kline_training_career_settlement(owner_key, settlement_id DESC);
CREATE INDEX IF NOT EXISTS idx_kline_training_career_cycle
  ON kline_training_career_settlement(owner_key, cycle_no, settlement_id);

-- === P7 社区舆情（票 67 起）===
-- PIT 只用 published_at；crawled_at 仅运维排查用。
-- social_author.latest_fans 的 NULL 表示「未知」，禁止写 0（票 67）。
CREATE TABLE IF NOT EXISTS social_post (
  id           bigserial PRIMARY KEY,
  platform     varchar(16) NOT NULL,
  post_id      varchar(64) NOT NULL,
  author_id    varchar(64) NOT NULL,
  symbol       varchar(16),
  title        text,
  body         text,
  url          text NOT NULL,
  published_at timestamptz NOT NULL,
  crawled_at   timestamptz NOT NULL DEFAULT now(),
  view_count   integer,
  reply_count  integer,
  useful_count integer,
  is_pinned    boolean NOT NULL DEFAULT false,
  content_hash varchar(64) NOT NULL,
  raw          jsonb NOT NULL DEFAULT '{}'::jsonb,
  images       jsonb NOT NULL DEFAULT '[]'::jsonb,
  code_version varchar(64),
  UNIQUE (platform, post_id)
);
CREATE INDEX IF NOT EXISTS idx_social_post_symbol_pub ON social_post (symbol, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_post_author_pub ON social_post (author_id, published_at DESC);

-- 个股热榜名次（跨股票不可比）；评论与热门话题分表存储。
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS hot_rank integer;
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS images jsonb NOT NULL DEFAULT '[]'::jsonb;

-- 票 72：正文补采状态；ok 之后列表层摘要不再覆盖正文。
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS detail_status varchar(16);
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS detail_fetched_at timestamptz;
ALTER TABLE social_post ADD COLUMN IF NOT EXISTS detail_error text;

-- 一帖多股（票 72）：source=attr 平台原生标签 / tag 正文 $股票$ 标签 / title 标题匹配。
-- 低置信 title 只用于页面检索，不进入因子计算。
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

-- LLM 帖子观点抽取（票 72）：与 llm_analysis（按票/日决策卡）分离，
-- 避免社交帖观点污染个股当日“最新分析”；quote 必须能在正文中逐字回查。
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

CREATE TABLE IF NOT EXISTS social_author (
  id            bigserial PRIMARY KEY,
  platform      varchar(16) NOT NULL,
  author_id     varchar(64) NOT NULL,
  name          text NOT NULL,
  profile_url   text,
  auth_level    text,
  latest_fans   integer,
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (platform, author_id)
);

-- 票 68：作者粉丝数快照（周频）。维表存最新值，本表存历史，两者不能合并。
CREATE TABLE IF NOT EXISTS social_author_stat (
  platform   varchar(16) NOT NULL,
  author_id  varchar(64) NOT NULL,
  stat_date  date NOT NULL,
  fans       integer,
  posts      integer,
  source     varchar(16) NOT NULL,
  PRIMARY KEY (platform, author_id, stat_date)
);
CREATE INDEX IF NOT EXISTS idx_social_author_stat_fans
  ON social_author_stat (platform, stat_date, fans DESC);
ALTER TABLE social_author ADD COLUMN IF NOT EXISTS latest_posts integer;
ALTER TABLE social_author ADD COLUMN IF NOT EXISTS fans_source varchar(16);

-- 票 69：博主评分（日频）。tier 记录 A/B/C 哪档降级，detail 保证分数可解释。
CREATE TABLE IF NOT EXISTS social_author_score (
  platform       varchar(16) NOT NULL,
  author_id      varchar(64) NOT NULL,
  score_date     date NOT NULL,
  score          real NOT NULL,
  fans_score     real,
  activity_score real,
  engage_score   real,
  breadth_score  real,
  rank           integer,
  tier           varchar(8) NOT NULL,
  detail         jsonb NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (platform, author_id, score_date)
);
CREATE INDEX IF NOT EXISTS idx_social_author_score_rank
  ON social_author_score (platform, score_date, rank);

-- 空结果与没抓过必须可区分（票 59 教训）；同主键重跑覆盖，历史不膨胀。
CREATE TABLE IF NOT EXISTS social_fetch_attempt (
  platform      varchar(16) NOT NULL,
  target_kind   varchar(16) NOT NULL,
  target_id     varchar(64) NOT NULL,
  provider      varchar(16) NOT NULL,
  biz_date      date NOT NULL,
  status        varchar(16) NOT NULL,
  error_kind    varchar(24),
  http_status   integer,
  items         integer NOT NULL DEFAULT 0,
  duration_ms   integer,
  code_version  varchar(64),
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  attempted_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (platform, target_kind, target_id, biz_date)
);
-- 平台公开人气个股榜：热度口径按平台/榜单隔离，不能跨站比绝对值。
CREATE TABLE IF NOT EXISTS social_stock_rank (
  id          bigserial PRIMARY KEY,
  platform    varchar(16) NOT NULL,
  board       varchar(24) NOT NULL,
  rank_date   date NOT NULL,
  symbol      varchar(16) NOT NULL,
  name        text,
  rank        integer NOT NULL,
  heat        double precision,
  change_pct  double precision,
  rank_change integer,
  concepts    jsonb NOT NULL DEFAULT '[]'::jsonb,
  extra       jsonb NOT NULL DEFAULT '{}'::jsonb,
  crawled_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (platform, board, rank_date, symbol)
);
CREATE INDEX IF NOT EXISTS idx_social_stock_rank_lookup
  ON social_stock_rank (platform, board, rank_date, rank);

-- 作者关注/持仓个股：focus=在个股吧发帖，holding=正文明确表达持仓意图。
CREATE TABLE IF NOT EXISTS social_author_stock (
  platform    varchar(16) NOT NULL,
  author_id   varchar(64) NOT NULL,
  symbol      varchar(16) NOT NULL,
  signal      varchar(16) NOT NULL,
  first_seen  date NOT NULL,
  last_seen   date NOT NULL,
  hits        integer NOT NULL DEFAULT 1,
  evidence    jsonb NOT NULL DEFAULT '[]'::jsonb,
  PRIMARY KEY (platform, author_id, symbol, signal)
);
CREATE INDEX IF NOT EXISTS idx_social_author_stock_symbol
  ON social_author_stock (symbol, last_seen DESC);

-- 社区采集股票宇宙：last_selected 超过保留期（交易日）即移除。
CREATE TABLE IF NOT EXISTS social_universe (
  symbol         varchar(16) PRIMARY KEY,
  first_selected date NOT NULL,
  last_selected  date NOT NULL,
  sources        jsonb NOT NULL DEFAULT '[]'::jsonb,
  updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_social_universe_last_selected
  ON social_universe (last_selected);

-- 博主发言监听：首次检查只落基线，之后只提醒库里没有的帖子。
CREATE TABLE IF NOT EXISTS social_watch (
  platform        varchar(16) NOT NULL,
  author_id       varchar(64) NOT NULL,
  author_name     text NOT NULL DEFAULT '',
  profile_url     text NOT NULL DEFAULT '',
  baseline_at     timestamptz,
  last_checked_at timestamptz,
  last_new_at     timestamptz,
  last_status     varchar(16),
  last_error      text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (platform, author_id)
);
CREATE INDEX IF NOT EXISTS idx_social_watch_new
  ON social_watch (last_new_at DESC NULLS LAST);

-- === end P7 ===

COMMIT;
