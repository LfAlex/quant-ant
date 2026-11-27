\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS etf_share_daily (
  trade_date      date NOT NULL,
  symbol          varchar(16) NOT NULL,
  name            varchar(64) NOT NULL,
  shares          numeric(24,4) NOT NULL,
  reference_price numeric(18,6),
  source          varchar(32),
  PRIMARY KEY (trade_date, symbol)
);

COMMIT;
