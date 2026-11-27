\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS stock_company_profile (
  symbol      varchar(16) PRIMARY KEY REFERENCES stock(symbol),
  payload     jsonb NOT NULL,
  source      text,
  fetched_at  timestamptz NOT NULL
);

COMMIT;
