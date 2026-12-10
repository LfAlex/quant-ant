-- 2026-11-29 提醒中心（P1-4）：告警规则与外部渠道订阅。
-- 站内告警始终保留；某类告警一旦配置了订阅，外部投递只走勾选通道，
-- 未配置时沿用 NOTIFY_ROUTES 默认路由。

CREATE TABLE IF NOT EXISTS alert_rule (
  rule_key   varchar(32) PRIMARY KEY,
  name       varchar(64) NOT NULL,
  kind       varchar(32) NOT NULL,
  severity   varchar(16) NOT NULL DEFAULT 'warning'
             CHECK (severity IN ('info', 'warning', 'critical')),
  enabled    boolean NOT NULL DEFAULT true,
  params     jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_at timestamptz NOT NULL DEFAULT now()
);

INSERT INTO alert_rule (rule_key, name, kind, severity, params) VALUES
  ('task_failure', '任务失败', 'task', 'warning', '{"window_hours": 24}'::jsonb),
  ('pipeline_issue', '日终链路降级/失败', 'system', 'critical', '{"max_running_hours": 6}'::jsonb),
  ('data_stale', '行情数据滞后', 'data_quality', 'warning', '{"max_lag_days": 1}'::jsonb)
ON CONFLICT (rule_key) DO NOTHING;

CREATE TABLE IF NOT EXISTS alert_subscription (
  kind       varchar(32) NOT NULL,
  channel    varchar(32) NOT NULL,
  enabled    boolean NOT NULL DEFAULT true,
  updated_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (kind, channel)
);
