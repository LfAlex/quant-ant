-- 票 112：发布审批单与锁箱重复访问标记
-- 可重复执行；fresh DB 结构以 bootstrap_db.sql 为准。

BEGIN;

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

-- 重复开锁箱：新记录带 access_no，并指向被作废的旧访问
ALTER TABLE research_lockbox_access
  ADD COLUMN IF NOT EXISTS access_no integer NOT NULL DEFAULT 1;
ALTER TABLE research_lockbox_access
  ADD COLUMN IF NOT EXISTS supersedes_access_id bigint
  REFERENCES research_lockbox_access(access_id);

COMMIT;
