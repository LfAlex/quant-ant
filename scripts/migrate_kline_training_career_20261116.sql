\set ON_ERROR_STOP on

BEGIN;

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

COMMIT;
