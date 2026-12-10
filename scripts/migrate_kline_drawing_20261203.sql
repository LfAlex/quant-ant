-- K 线画线持久化：个股按 owner + 标的/周期/复权，训练按 owner + 会话/周期隔离
CREATE TABLE IF NOT EXISTS kline_drawing (
    drawing_id  BIGSERIAL PRIMARY KEY,
    owner_key   VARCHAR(64) NOT NULL,
    scope_type  VARCHAR(16) NOT NULL,
    scope_key   VARCHAR(200) NOT NULL,
    drawings    JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT kline_drawing_scope_uniq UNIQUE (owner_key, scope_type, scope_key)
);

CREATE INDEX IF NOT EXISTS idx_kline_drawing_scope
    ON kline_drawing (scope_type, scope_key);
