BEGIN;
SET LOCAL lock_timeout = '3s';
ALTER TABLE factor_rollout ALTER COLUMN mode TYPE varchar(16),
    ALTER COLUMN status TYPE varchar(24);
ALTER TABLE factor_rollout_item ALTER COLUMN status TYPE varchar(16);
COMMIT;
