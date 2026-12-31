-- AI 研究子系统：建表与存量字段迁移（票 92，2026-12-12）
-- 幂等：可重复执行。运行方式：
--   PGPASSWORD=quant psql -h 127.0.0.1 -U quant -d quant -f scripts/migrate_ai_research_20261212.sql

BEGIN;

-- 先按固定顺序拿排他锁：这些表同时被 API/派发器写入，
-- 若边建外键边改约束会与短事务形成锁顺序反转（实测死锁）。
LOCK TABLE task_run, strategy_config, factor_lineage, factor_registry
  IN ACCESS EXCLUSIVE MODE;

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
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_research_campaign_status
  ON research_campaign (status, created_at DESC);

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

CREATE TABLE IF NOT EXISTS publish_record (
  publish_id       bigserial PRIMARY KEY,
  snapshot_id      bigint NOT NULL REFERENCES research_snapshot(snapshot_id),
  trial_id         bigint REFERENCES research_trial(trial_id),
  strategy_id      integer NOT NULL REFERENCES strategy_config(strategy_id),
  from_version     integer,
  to_version       integer NOT NULL,
  from_config_hash varchar(64),
  to_config_hash   varchar(64) NOT NULL,
  mode             varchar(12) NOT NULL DEFAULT 'normal'
                   CHECK (mode IN ('normal','rebase','rollback')),
  approval_by      varchar(64) NOT NULL,
  approval_note    text,
  published_by     varchar(64) NOT NULL,
  status           varchar(12) NOT NULL DEFAULT 'published'
                   CHECK (status IN ('published','rolled_back','failed')),
  error            text,
  effective_from   date NOT NULL,
  published_at     timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_publish_idem UNIQUE (snapshot_id, to_config_hash, mode)
);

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
  mode           varchar(12) NOT NULL DEFAULT 'partial'
                 CHECK (mode IN ('partial','all_or_nothing')),
  scope          jsonb NOT NULL,
  include_cross_owner boolean NOT NULL DEFAULT false,
  status         varchar(16) NOT NULL DEFAULT 'preview'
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
  status         varchar(12) NOT NULL DEFAULT 'pending'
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
  CONSTRAINT uq_market_rule UNIQUE (board, effective_from)
);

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

-- 任务类型：新增研究试验与因子回填
ALTER TABLE task_run DROP CONSTRAINT IF EXISTS task_run_kind_check;
ALTER TABLE task_run ADD CONSTRAINT task_run_kind_check CHECK (kind IN
  ('daily_ingest','daily_pipeline','strategy_backtest','replay_ingest','board_refresh',
   'index_refresh','social_ingest','social_watch','walk_forward','ai_research_trial',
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
