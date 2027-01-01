CREATE TABLE IF NOT EXISTS research_search (
    search_id bigserial PRIMARY KEY,
    campaign_id bigint NOT NULL UNIQUE REFERENCES research_campaign(campaign_id),
    spec jsonb NOT NULL,
    proposals jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
