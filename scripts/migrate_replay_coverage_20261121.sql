\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS alt_data_coverage (
  trade_date    date NOT NULL,
  channel       varchar(32) NOT NULL,
  row_count     integer NOT NULL CHECK (row_count >= 0),
  fetched_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trade_date, channel),
  CONSTRAINT alt_data_coverage_channel_check
    CHECK (channel IN ('limit_pool', 'top_traders', 'margin'))
);

COMMIT;
