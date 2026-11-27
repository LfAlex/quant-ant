\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS kline_training_session (
  session_id          uuid PRIMARY KEY,
  status              varchar(16) NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'finished')),
  owner_key           varchar(64) NOT NULL DEFAULT 'local',
  snapshot            jsonb NOT NULL,
  config              jsonb NOT NULL,
  current_index       integer NOT NULL,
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
  created_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (session_id, decision_index),
  UNIQUE (session_id, revealed_index)
);

COMMIT;
