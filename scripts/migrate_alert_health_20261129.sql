-- P0-2 策略健康监控 + 统一告警事件表（P1-4 提醒中心复用）。
CREATE TABLE IF NOT EXISTS strategy_health (
  strategy_id   integer PRIMARY KEY REFERENCES strategy_config(strategy_id) ON DELETE CASCADE,
  portfolio_id  integer REFERENCES paper_portfolio(portfolio_id) ON DELETE SET NULL,
  as_of         date NOT NULL,
  status        varchar(16) NOT NULL,            -- ok / watch / alert
  score         numeric(6,2),                    -- 0-100，越低越差
  metrics       jsonb NOT NULL DEFAULT '{}'::jsonb,
  reasons       jsonb NOT NULL DEFAULT '[]'::jsonb,
  updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS alert_event (
  alert_id     bigserial PRIMARY KEY,
  created_at   timestamptz NOT NULL DEFAULT now(),
  kind         varchar(32) NOT NULL,             -- strategy_health / data_quality / task / social / system
  severity     varchar(16) NOT NULL,             -- info / warning / critical
  source       varchar(32) NOT NULL,             -- strategy / data / task / social
  source_ref   varchar(128),
  trade_date   date,
  title        varchar(200) NOT NULL,
  body         text,
  payload      jsonb NOT NULL DEFAULT '{}'::jsonb,
  dedupe_key   varchar(160) NOT NULL,
  read_at      timestamptz,
  delivered    jsonb NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE (dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_alert_event_created
  ON alert_event (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_alert_event_unread
  ON alert_event (created_at DESC) WHERE read_at IS NULL;
