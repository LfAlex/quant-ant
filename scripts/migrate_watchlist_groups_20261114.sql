\set ON_ERROR_STOP on
BEGIN;

CREATE TABLE IF NOT EXISTS watchlist_group (
  group_id    bigserial PRIMARY KEY,
  name        varchar(64) NOT NULL UNIQUE,
  is_default  boolean NOT NULL DEFAULT false,
  created_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO watchlist_group (name, is_default)
VALUES ('默认分组', true)
ON CONFLICT (name) DO UPDATE SET is_default = true;

ALTER TABLE watchlist_item ADD COLUMN IF NOT EXISTS group_id bigint;
UPDATE watchlist_item w
SET group_id = g.group_id
FROM watchlist_group g
WHERE w.group_id IS NULL AND g.is_default;
ALTER TABLE watchlist_item ALTER COLUMN group_id SET NOT NULL;

DO $$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'watchlist_item'::regclass AND contype = 'f' AND conname = 'watchlist_item_group_id_fkey'
  ) THEN
    ALTER TABLE watchlist_item
      ADD CONSTRAINT watchlist_item_group_id_fkey
      FOREIGN KEY (group_id) REFERENCES watchlist_group(group_id) ON DELETE CASCADE;
  END IF;
END $$;

ALTER TABLE watchlist_item DROP CONSTRAINT IF EXISTS watchlist_item_pkey;
ALTER TABLE watchlist_item ADD CONSTRAINT watchlist_item_pkey PRIMARY KEY (group_id, symbol);
CREATE INDEX IF NOT EXISTS idx_watchlist_item_symbol ON watchlist_item(symbol);

COMMIT;
