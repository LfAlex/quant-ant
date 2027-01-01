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

ALTER TABLE corporate_event_ruling
  ADD COLUMN IF NOT EXISTS alloc_price numeric(14,6),
  ADD COLUMN IF NOT EXISTS alloc_ratio numeric(14,6);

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

-- 同名 active 策略的唯一性按用户约束，由用户迁移建立。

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
    ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest', 'board_refresh', 'index_refresh', 'anchor_check', 'social_ingest', 'social_watch', 'walk_forward')),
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
    ('daily_ingest', 'daily_pipeline', 'strategy_backtest', 'replay_ingest', 'board_refresh', 'index_refresh', 'anchor_check', 'social_ingest', 'social_watch', 'walk_forward')),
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
INSERT INTO watchlist_group (name, is_default)
SELECT '默认分组', true WHERE NOT EXISTS (SELECT 1 FROM watchlist_group)
ON CONFLICT DO NOTHING;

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

-- 先建依赖表，最后设置用户归属。复用历史 DDL，不重复覆盖已有角色菜单授权。
\ir migrate_paper_portfolio_20261129.sql
\ir migrate_paper_trade_reason_20261202.sql
\ir migrate_paper_trade_signal_20261202.sql
\ir migrate_alert_health_20261129.sql
\ir migrate_alert_rules_20261129.sql
\ir migrate_social_signal_20261129.sql
\ir migrate_llm_feedback_20261129.sql
\ir migrate_research_20261129.sql
SELECT to_regclass('app_user') IS NULL AS bootstrap_auth \gset
\if :bootstrap_auth
  \ir migrate_user_auth_20261129.sql
  \ir migrate_pipeline_lock_menu_20261130.sql
  \ir migrate_strategy_library_20261205.sql
  \ir migrate_lab_menu_20261212.sql
  \ir migrate_publish_menu_20261212.sql
  -- 与 migrate_factor_operations_menu.sql 同步，沿用外层事务。
INSERT INTO app_menu(code,path,label,group_code,group_label,group_sort,sort,admin_only)
VALUES ('strategy.rollouts','/lab/rollouts','因子升级','strategy','策略研究',30,28,false),
       ('strategy.backfill','/lab/backfill','因子回填','strategy','策略研究',30,29,false)
ON CONFLICT (code) DO NOTHING;
INSERT INTO app_role_menu(role_id,menu_id)
SELECT rights.role_id, target.menu_id
FROM app_role_menu rights JOIN app_menu source ON source.menu_id=rights.menu_id
CROSS JOIN app_menu target
WHERE source.code='strategy.publish' AND target.code IN ('strategy.rollouts','strategy.backfill')
ON CONFLICT DO NOTHING;
\endif

-- 仅复用滚动验证表结构，保留本脚本中新版任务类型约束。
-- P2-9 策略 walk-forward 复验（固定当前配置，滚动训练/样本外检验）
CREATE TABLE IF NOT EXISTS strategy_walk_forward (
  wf_id          bigserial PRIMARY KEY,
  strategy_id    integer NOT NULL REFERENCES strategy_config(strategy_id) ON DELETE CASCADE,
  strategy_name  varchar(160) NOT NULL,
  status         varchar(16) NOT NULL DEFAULT 'running'
                 CHECK (status IN ('running', 'done', 'failed', 'cancelled')),
  params         jsonb NOT NULL DEFAULT '{}'::jsonb,
  folds          jsonb NOT NULL DEFAULT '[]'::jsonb,
  summary        jsonb NOT NULL DEFAULT '{}'::jsonb,
  error          text,
  task_id        bigint,
  started_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_strategy_walk_forward_strategy
  ON strategy_walk_forward (strategy_id, wf_id DESC);

CREATE INDEX IF NOT EXISTS idx_strategy_walk_forward_created
  ON strategy_walk_forward (created_at DESC);

-- === end P7 ===

-- === AI 研究子系统（票 92，与 migrate_ai_research_20261212.sql 同步）===

CREATE TABLE IF NOT EXISTS research_campaign (
  campaign_id      bigserial PRIMARY KEY,
  name             varchar(80) NOT NULL,
  goal             text NOT NULL,
  base_strategy_id integer REFERENCES strategy_config(strategy_id),
  base_version     integer,
  base_config_hash varchar(64),
  status           varchar(24) NOT NULL DEFAULT 'draft'
                   CHECK (status IN ('draft','running','paused','budget_exceeded',
                                     'converged','awaiting_review','completed','rejected')),
  budget           jsonb NOT NULL DEFAULT '{}'::jsonb,
  usage            jsonb NOT NULL DEFAULT '{}'::jsonb,
  protocol         jsonb NOT NULL,
  protocol_hash    varchar(64) NOT NULL,
  model            varchar(64),
  prompt_hash      varchar(64),
  created_by       varchar(64) NOT NULL,
  owner_id         integer,
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_research_campaign_status
  ON research_campaign (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_research_campaign_owner
  ON research_campaign (owner_id, created_at DESC);

-- 假设先于 trial 建表：research_trial.hypothesis_id 需要它存在
CREATE TABLE IF NOT EXISTS research_hypothesis (
  hypothesis_id      bigserial PRIMARY KEY,
  campaign_id        bigint NOT NULL REFERENCES research_campaign(campaign_id),
  statement          text NOT NULL,
  expected_direction varchar(8) NOT NULL CHECK (expected_direction IN ('positive','negative','nonlinear')),
  expected_ic_low    numeric(6,4),
  expected_ic_high   numeric(6,4),
  falsify_if         jsonb NOT NULL,
  test_plan          jsonb NOT NULL DEFAULT '{}'::jsonb,
  verdict            varchar(16) NOT NULL DEFAULT 'pending'
                     CHECK (verdict IN ('pending','supported','refuted','inconclusive')),
  evidence_trial_ids bigint[] NOT NULL DEFAULT '{}',
  created_at         timestamptz NOT NULL DEFAULT now(),
  closed_at          timestamptz
);

CREATE TABLE IF NOT EXISTS research_snapshot (
  snapshot_id       bigserial PRIMARY KEY,
  campaign_id       bigint REFERENCES research_campaign(campaign_id),
  strategy_id       integer NOT NULL REFERENCES strategy_config(strategy_id),
  strategy_version  integer NOT NULL,
  config_hash       varchar(64) NOT NULL,
  config            jsonb NOT NULL,
  factor_versions   jsonb NOT NULL,
  data_snapshot_date date NOT NULL,
  data_fingerprint  varchar(64) NOT NULL,
  rule_set_hash     varchar(64) NOT NULL,
  protocol          jsonb NOT NULL,
  protocol_hash     varchar(64) NOT NULL,
  content_hash      varchar(64) NOT NULL,
  created_by        varchar(64) NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_research_snapshot_content UNIQUE (content_hash)
);

CREATE TABLE IF NOT EXISTS research_generation (
  generation_id     bigserial PRIMARY KEY,
  campaign_id       bigint NOT NULL REFERENCES research_campaign(campaign_id),
  generation_no     integer NOT NULL,
  status            varchar(16) NOT NULL DEFAULT 'open'
                    CHECK (status IN ('open','converged','stopped','budget_exceeded')),
  n_trial           integer NOT NULL DEFAULT 0,
  n_eff             numeric(10,2),
  pbo               numeric(6,4),
  matrix_artifact_id bigint,
  frozen_params     jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at        timestamptz NOT NULL DEFAULT now(),
  closed_at         timestamptz,
  CONSTRAINT uq_research_generation UNIQUE (campaign_id, generation_no)
);

CREATE TABLE IF NOT EXISTS research_action (
  action_id        bigserial PRIMARY KEY,
  campaign_id      bigint NOT NULL REFERENCES research_campaign(campaign_id),
  trial_id         bigint,
  action_type      varchar(32) NOT NULL,
  request          jsonb NOT NULL,
  response         jsonb,
  validation       jsonb NOT NULL DEFAULT '{}'::jsonb,
  error_code       varchar(48),
  idempotency_key  varchar(160) NOT NULL,
  tokens_in        integer NOT NULL DEFAULT 0,
  tokens_out       integer NOT NULL DEFAULT 0,
  tokens_cached    integer NOT NULL DEFAULT 0,
  cost_cny         numeric(12,6) NOT NULL DEFAULT 0,
  latency_ms       integer,
  created_at       timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_research_action_idem UNIQUE (idempotency_key)
);

CREATE TABLE IF NOT EXISTS research_search (
    search_id bigserial PRIMARY KEY,
    campaign_id bigint NOT NULL UNIQUE REFERENCES research_campaign(campaign_id),
    spec jsonb NOT NULL,
    proposals jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS research_trial (
  trial_id              bigserial PRIMARY KEY,
  campaign_id           bigint NOT NULL REFERENCES research_campaign(campaign_id),
  generation_id         bigint NOT NULL REFERENCES research_generation(generation_id),
  parent_trial_id       bigint REFERENCES research_trial(trial_id),
  snapshot_id           bigint NOT NULL REFERENCES research_snapshot(snapshot_id),
  hypothesis_id         bigint REFERENCES research_hypothesis(hypothesis_id),
  action_type           varchar(32) NOT NULL,
  spec_hash             varchar(64) NOT NULL,
  resolved_config       jsonb NOT NULL,
  resolved_config_hash  varchar(64) NOT NULL,
  config_schema_version integer NOT NULL,
  defaulted_fields      text[] NOT NULL DEFAULT '{}',
  draft_strategy_id     integer REFERENCES strategy_config(strategy_id),
  task_id               bigint REFERENCES task_run(task_id),
  status                varchar(16) NOT NULL DEFAULT 'received'
                        CHECK (status IN ('received','validated','queued','running',
                                          'succeeded','failed','cancelled','scored','skipped')),
  error_code            varchar(48),
  error_detail          text,
  created_at            timestamptz NOT NULL DEFAULT now(),
  finished_at           timestamptz,
  CONSTRAINT uq_research_trial_spec UNIQUE (campaign_id, spec_hash)
);
CREATE INDEX IF NOT EXISTS idx_research_trial_campaign
  ON research_trial (campaign_id, generation_id, created_at DESC);

CREATE TABLE IF NOT EXISTS research_metric (
  metric_id     bigserial PRIMARY KEY,
  trial_id      bigint NOT NULL REFERENCES research_trial(trial_id) ON DELETE CASCADE,
  window_name   varchar(24) NOT NULL,
  metrics       jsonb NOT NULL,
  sample_n      integer,
  coverage      numeric(6,4),
  psr           numeric(6,4),
  dsr           numeric(6,4),
  verdict       varchar(16) NOT NULL DEFAULT 'ok'
                CHECK (verdict IN ('ok','indeterminate','insufficient')),
  created_at    timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_research_metric UNIQUE (trial_id, window_name)
);

CREATE TABLE IF NOT EXISTS research_artifact (
  artifact_id    bigserial PRIMARY KEY,
  trial_id       bigint REFERENCES research_trial(trial_id) ON DELETE CASCADE,
  kind           varchar(24) NOT NULL,
  uri            text NOT NULL,
  schema_version varchar(16) NOT NULL,
  row_count      integer,
  content_hash   varchar(64) NOT NULL,
  bytes          bigint,
  created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS research_memory (
  memory_id       bigserial PRIMARY KEY,
  campaign_id     bigint REFERENCES research_campaign(campaign_id),
  claim           text NOT NULL,
  evidence        jsonb NOT NULL DEFAULT '{}'::jsonb,
  source_trial_id bigint REFERENCES research_trial(trial_id),
  valid_from      date NOT NULL,
  visible_as_of   date NOT NULL,
  status          varchar(12) NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active','retracted')),
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_research_memory_asof
  ON research_memory (campaign_id, visible_as_of DESC);

CREATE TABLE IF NOT EXISTS research_shadow_day (
  baseline_id integer NOT NULL REFERENCES strategy_config(strategy_id),
  candidate_id integer NOT NULL REFERENCES strategy_config(strategy_id),
  trade_date date NOT NULL,
  signals jsonb NOT NULL,
  result jsonb NOT NULL,
  costs jsonb NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (baseline_id,candidate_id,trade_date),
  CHECK (baseline_id <> candidate_id)
);

CREATE TABLE IF NOT EXISTS publish_record (
  publish_id       bigserial PRIMARY KEY,
  snapshot_id      bigint REFERENCES research_snapshot(snapshot_id),
  trial_id         bigint REFERENCES research_trial(trial_id),
  strategy_id      integer NOT NULL REFERENCES strategy_config(strategy_id),
  from_version     integer,
  to_version       integer NOT NULL,
  from_config_hash varchar(64),
  to_config_hash   varchar(64) NOT NULL,
  mode             varchar(12) NOT NULL DEFAULT 'normal'
                   CHECK (mode IN ('normal','rebase','rollback')),
  approval_by      varchar(64) NOT NULL,
  approval_mode    varchar(16) NOT NULL DEFAULT 'dual'
                   CHECK (approval_mode IN ('dual','degraded_single')),
  approval_note    text,
  published_by     varchar(64) NOT NULL,
  status           varchar(12) NOT NULL DEFAULT 'published'
                   CHECK (status IN ('published','rolled_back','failed')),
  error            text,
  effective_from   date NOT NULL,
  published_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_publish_idem UNIQUE (snapshot_id, to_config_hash, mode)
);
CREATE INDEX IF NOT EXISTS idx_publish_record_effective
  ON publish_record (strategy_id, effective_from DESC);

-- 审批单：追加写，不原地改；发布时以 approval_id 引用
CREATE TABLE IF NOT EXISTS publish_approval (
  approval_id    bigserial PRIMARY KEY,
  snapshot_id    bigint NOT NULL REFERENCES research_snapshot(snapshot_id),
  trial_id       bigint REFERENCES research_trial(trial_id),
  strategy_id    integer NOT NULL REFERENCES strategy_config(strategy_id),
  requested_by   varchar(64) NOT NULL,
  approval_by    varchar(64) NOT NULL,
  approval_note  text NOT NULL,
  approval_mode  varchar(16) NOT NULL
                 CHECK (approval_mode IN ('dual','degraded_single')),
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_publish_approval_target
  ON publish_approval (snapshot_id, trial_id, created_at DESC);

-- 锁箱访问审计：在研究快照之外单独授权、单独记账
CREATE TABLE IF NOT EXISTS research_lockbox_access (
  access_id      bigserial PRIMARY KEY,
  campaign_id    bigint NOT NULL REFERENCES research_campaign(campaign_id),
  snapshot_id    bigint REFERENCES research_snapshot(snapshot_id),
  trial_id       bigint REFERENCES research_trial(trial_id),
  granted_by     varchar(64) NOT NULL,
  grant_reason   text NOT NULL,
  metric_names   text[] NOT NULL DEFAULT '{}',
  candidate_modified_after boolean NOT NULL DEFAULT false,
  access_no      integer NOT NULL DEFAULT 1,
  supersedes_access_id bigint REFERENCES research_lockbox_access(access_id),
  accessed_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS model_usage (
  usage_id       bigserial PRIMARY KEY,
  campaign_id    bigint NOT NULL REFERENCES research_campaign(campaign_id),
  round_no       integer,
  model          varchar(64) NOT NULL,
  tokens_in      integer NOT NULL DEFAULT 0,
  tokens_out     integer NOT NULL DEFAULT 0,
  tokens_cached  integer NOT NULL DEFAULT 0,
  price_version  varchar(32) NOT NULL,
  cost_cny       numeric(12,6) NOT NULL DEFAULT 0,
  latency_ms     integer,
  retry_count    integer NOT NULL DEFAULT 0,
  created_at     timestamptz NOT NULL DEFAULT now()
);

-- 因子不可变版本（factor_registry 只存当前态）
CREATE TABLE IF NOT EXISTS factor_version (
  factor_name    varchar(64) NOT NULL,
  version        integer NOT NULL,
  source         varchar(8) NOT NULL CHECK (source IN ('manual','ai')),
  spec           jsonb NOT NULL,
  dsl_hash       varchar(64) NOT NULL,
  input_fields   text[] NOT NULL DEFAULT '{}',
  lookback_days  integer NOT NULL DEFAULT 0,
  status         varchar(12) NOT NULL DEFAULT 'active'
                 CHECK (status IN ('staging','active','deprecated','retired')),
  last_editor    varchar(8) NOT NULL DEFAULT 'manual'
                 CHECK (last_editor IN ('manual','ai','system')),
  known_defect   boolean NOT NULL DEFAULT false,
  created_by     varchar(64) NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (factor_name, version)
);

CREATE TABLE IF NOT EXISTS factor_rollout (
  rollout_id     bigserial PRIMARY KEY,
  factor_name    varchar(64) NOT NULL,
  from_version   integer NOT NULL,
  to_version     integer NOT NULL,
  mode           varchar(16) NOT NULL DEFAULT 'partial'
                 CHECK (mode IN ('partial','all_or_nothing')),
  scope          jsonb NOT NULL,
  include_cross_owner boolean NOT NULL DEFAULT false,
  status         varchar(24) NOT NULL DEFAULT 'preview'
                 CHECK (status IN ('preview','ready','committing','committed',
                                   'partially_committed','failed','rolled_back')),
  n_target       integer NOT NULL DEFAULT 0,
  n_ok           integer NOT NULL DEFAULT 0,
  n_skipped      integer NOT NULL DEFAULT 0,
  triggered_by   varchar(64) NOT NULL,
  approval_by    varchar(64),
  approval_note  text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  committed_at   timestamptz
);

CREATE TABLE IF NOT EXISTS factor_rollout_item (
  item_id        bigserial PRIMARY KEY,
  rollout_id     bigint NOT NULL REFERENCES factor_rollout(rollout_id) ON DELETE CASCADE,
  strategy_id    integer NOT NULL REFERENCES strategy_config(strategy_id),
  strategy_name  varchar(64) NOT NULL,
  from_version   integer NOT NULL,
  to_strategy_version integer,
  gate_result    jsonb NOT NULL DEFAULT '{}'::jsonb,
  status         varchar(16) NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','preview_ok','preview_failed',
                                   'committed','skipped','failed','rolled_back')),
  skip_reason    varchar(48),
  stale_research boolean NOT NULL DEFAULT false,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_factor_rollout_item UNIQUE (rollout_id, strategy_id)
);

-- 制度参数时间表：涨跌幅/费率随制度变更，不能写成常数
CREATE TABLE IF NOT EXISTS market_rule_version (
  rule_id          bigserial PRIMARY KEY,
  board            varchar(16) NOT NULL,
  effective_from   date NOT NULL,
  effective_to     date,
  price_limit_pct  numeric(5,4) NOT NULL,
  stamp_tax_rate   numeric(8,6) NOT NULL,
  transfer_fee_rate numeric(8,6) NOT NULL DEFAULT 0.00001,
  min_commission   numeric(8,2) NOT NULL DEFAULT 5,
  lot_size         integer NOT NULL DEFAULT 100,
  t_plus           integer NOT NULL DEFAULT 1,
  commission_rate  numeric(8,6) NOT NULL DEFAULT 0.0003,
  participation_cap numeric(6,4) NOT NULL DEFAULT 0.1,
  impact_coef      numeric(6,4) NOT NULL DEFAULT 0.05,
  max_impact       numeric(6,4) NOT NULL DEFAULT 0.02,
  first_day_no_limit boolean NOT NULL DEFAULT true,
  CONSTRAINT uq_market_rule UNIQUE (board, effective_from)
);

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

-- 统计风险模型版本：参数与产物都必须可复现
CREATE TABLE IF NOT EXISTS risk_model_version (
  version_id        bigserial PRIMARY KEY,
  effective_date    date NOT NULL,
  style_def_version varchar(16) NOT NULL,
  industry_map_version varchar(16) NOT NULL,
  window_days       integer NOT NULL DEFAULT 504,
  halflife_days     integer NOT NULL DEFAULT 90,
  use_newey_west    boolean NOT NULL DEFAULT true,
  use_eigen_adjust  boolean NOT NULL DEFAULT true,
  use_bayes_shrink  boolean NOT NULL DEFAULT true,
  use_vol_regime    boolean NOT NULL DEFAULT true,
  status            varchar(12) NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active','degraded','retired')),
  bias_stat         numeric(6,4),
  created_by        varchar(64) NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_risk_model_version UNIQUE (effective_date, style_def_version, industry_map_version)
);

CREATE TABLE IF NOT EXISTS risk_model_artifact (
  version_id    bigint NOT NULL REFERENCES risk_model_version(version_id) ON DELETE CASCADE,
  trade_date    date NOT NULL,
  exposure_uri  text NOT NULL,
  cov_uri       text NOT NULL,
  exposure_hash varchar(64) NOT NULL,
  cov_hash      varchar(64) NOT NULL,
  n_stock       integer,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (version_id, trade_date)
);

-- 强化学习训练记账：N_eff 口径必须可审计
CREATE TABLE IF NOT EXISTS rl_training_run (
  run_id          bigserial PRIMARY KEY,
  campaign_id     bigint REFERENCES research_campaign(campaign_id),
  algo            varchar(16) NOT NULL,
  env_version     varchar(32) NOT NULL,
  reward_spec     jsonb NOT NULL,
  state_dim       integer,
  action_dim      integer,
  seed            integer NOT NULL,
  n_episode       integer NOT NULL DEFAULT 0,
  n_step          integer NOT NULL DEFAULT 0,
  eff_trials      numeric(12,2),
  checkpoint_uri  text,
  checkpoint_hash varchar(64),
  bc_r2           numeric(6,4),
  status          varchar(12) NOT NULL DEFAULT 'running'
                  CHECK (status IN ('running','done','failed','rejected','observing')),
  created_at      timestamptz NOT NULL DEFAULT now(),
  finished_at     timestamptz
);

-- 因子值物化清单：按 (name, version, trade_date) 区分，旧版本不覆盖
CREATE TABLE IF NOT EXISTS factor_value_manifest (
  factor_name  varchar(64) NOT NULL,
  version      integer NOT NULL,
  trade_date   date NOT NULL,
  uri          text NOT NULL,
  row_count    integer,
  output_hash  varchar(64) NOT NULL,
  status       varchar(12) NOT NULL DEFAULT 'ready'
               CHECK (status IN ('pending','ready','drift','missing')),
  computed_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (factor_name, version, trade_date)
);

CREATE TABLE IF NOT EXISTS factor_backfill_job (
  job_id         bigserial PRIMARY KEY,
  factor_name    varchar(64) NOT NULL,
  version        integer NOT NULL,
  date_from      date NOT NULL,
  date_to        date NOT NULL,
  status         varchar(12) NOT NULL DEFAULT 'queued'
                 CHECK (status IN ('queued','running','paused','done','failed','cancelled')),
  progress_done  integer NOT NULL DEFAULT 0,
  progress_total integer NOT NULL DEFAULT 0,
  task_id        bigint REFERENCES task_run(task_id),
  created_by     varchar(64) NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  finished_at    timestamptz,
  CONSTRAINT uq_factor_backfill UNIQUE (factor_name, version, date_from, date_to)
);

-- 数据指纹台账（票 99 写入）：日线是覆盖写，指纹是修订判定的唯一依据
CREATE TABLE IF NOT EXISTS data_fingerprint (
  fingerprint_date date NOT NULL,
  scope            varchar(32) NOT NULL,
  content_hash     varchar(64) NOT NULL,
  row_count        integer,
  detail           jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (fingerprint_date, scope)
);
CREATE INDEX IF NOT EXISTS idx_data_fingerprint_scope
  ON data_fingerprint (scope, fingerprint_date);

-- 指纹修订记录：主表按 (日期, scope) 只留最新值，旧哈希只能在这里追溯
CREATE TABLE IF NOT EXISTS data_fingerprint_revision (
  revision_id   bigserial PRIMARY KEY,
  fingerprint_date date NOT NULL,
  scope         varchar(32) NOT NULL,
  old_hash      varchar(64) NOT NULL,
  old_row_count integer,
  new_hash      varchar(64) NOT NULL,
  new_row_count integer,
  row_delta     integer,
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  detected_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_fingerprint_revision_scope
  ON data_fingerprint_revision (scope, fingerprint_date);

-- 任务类型：新增研究试验与因子回填
ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest','daily_pipeline','strategy_backtest','replay_ingest','board_refresh',
   'index_refresh','anchor_check','social_ingest','social_watch','walk_forward','ai_research_trial',
   'factor_backfill'));

-- 来源标识：origin 不可变；last_editor 每次追加版本时更新
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS origin varchar(8) NOT NULL DEFAULT 'manual';
ALTER TABLE strategy_config DROP CONSTRAINT IF EXISTS strategy_config_origin_check;
ALTER TABLE strategy_config ADD CONSTRAINT strategy_config_origin_check
  CHECK (origin IN ('factory','manual','ai'));
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS last_editor varchar(8) NOT NULL DEFAULT 'manual';
ALTER TABLE strategy_config DROP CONSTRAINT IF EXISTS strategy_config_last_editor_check;
ALTER TABLE strategy_config ADD CONSTRAINT strategy_config_last_editor_check
  CHECK (last_editor IN ('manual','ai','system'));
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS ai_campaign_id bigint;
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS ai_trial_id bigint;
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS config_schema_version integer NOT NULL DEFAULT 1;
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS owner_id integer;
ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS source varchar(8) NOT NULL DEFAULT 'manual';
CREATE INDEX IF NOT EXISTS idx_strategy_config_origin ON strategy_config (origin, status);

-- 因子侧：AI 因子要在因子列表里标得出来
ALTER TABLE factor_registry DROP CONSTRAINT IF EXISTS factor_registry_source_type_check;
ALTER TABLE factor_registry ADD CONSTRAINT factor_registry_source_type_check
  CHECK (source_type IN ('manual','system','ai'));

-- 血缘必须能装下同一天的两个版本
ALTER TABLE factor_lineage DROP CONSTRAINT IF EXISTS uq_factor_lineage_name_date;
ALTER TABLE factor_lineage DROP CONSTRAINT IF EXISTS factor_lineage_factor_name_data_snapshot_date_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_factor_lineage_name_version_date
  ON factor_lineage (factor_name, factor_version, data_snapshot_date);

-- 乐观并发查 lineage->>'config_hash'
CREATE INDEX IF NOT EXISTS idx_strategy_config_hash
  ON strategy_config (name, (lineage->>'config_hash'));

COMMIT;
