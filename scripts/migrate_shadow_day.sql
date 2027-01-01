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
