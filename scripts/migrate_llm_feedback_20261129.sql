-- P2-8 AI 反馈与模型对比：每条 LLM 分析至多一条人工反馈（有用/没用 + 备注）。
-- 模型对比看板按 model / prompt_hash 聚合 llm_analysis、引用核对、T+N 命中与反馈。

CREATE TABLE IF NOT EXISTS llm_feedback (
  feedback_id bigserial PRIMARY KEY,
  analysis_id bigint NOT NULL UNIQUE REFERENCES llm_analysis (analysis_id) ON DELETE CASCADE,
  verdict     varchar(16) NOT NULL CHECK (verdict IN ('useful', 'not_useful')),
  note        text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_llm_feedback_updated ON llm_feedback (updated_at DESC);
