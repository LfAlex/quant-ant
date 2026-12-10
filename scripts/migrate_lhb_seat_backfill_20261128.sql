-- 龙虎榜席位明细历史补采断点表。
-- 按 (trade_date, symbol) 记录每次抓取的结果，支持中断后续跑；
-- 只做补采台账，不改写 top_traders 的汇总行（seat_name = ''）。
CREATE TABLE IF NOT EXISTS lhb_seat_backfill (
  trade_date  date NOT NULL,
  symbol      varchar(16) NOT NULL,
  status      varchar(16) NOT NULL,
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
