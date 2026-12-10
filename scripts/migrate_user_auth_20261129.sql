-- 2026-11-29 用户体系：登录会话、RBAC 菜单权限、个人数据归属与用户级设置。
-- 幂等：可重复执行。
-- 存量无主数据（owner_id IS NULL / 训练 owner_key='local'）由 scripts.init_admin 认领给初始超管。

CREATE TABLE IF NOT EXISTS app_role (
  role_id     bigserial PRIMARY KEY,
  code        varchar(32) NOT NULL UNIQUE,
  name        varchar(64) NOT NULL,
  is_super    boolean NOT NULL DEFAULT false,
  is_system   boolean NOT NULL DEFAULT false,
  description text NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO app_role (code, name, is_super, is_system, description) VALUES
  ('super_admin', '超级管理员', true, true, '拥有全部数据与菜单权限'),
  ('default', '普通用户', false, true, '默认角色：除任务管理与系统管理外全部菜单')
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS app_user (
  user_id              bigserial PRIMARY KEY,
  username             varchar(64) NOT NULL UNIQUE,
  display_name         varchar(64) NOT NULL DEFAULT '',
  password_hash        text NOT NULL,
  role_id              bigint NOT NULL REFERENCES app_role(role_id) ON DELETE RESTRICT,
  is_active            boolean NOT NULL DEFAULT true,
  must_change_password boolean NOT NULL DEFAULT false,
  last_login_at        timestamptz,
  created_at           timestamptz NOT NULL DEFAULT now(),
  updated_at           timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_app_user_role ON app_user (role_id);

CREATE TABLE IF NOT EXISTS app_menu (
  menu_id     bigserial PRIMARY KEY,
  code        varchar(64) NOT NULL UNIQUE,
  path        varchar(128) NOT NULL UNIQUE,
  label       varchar(64) NOT NULL,
  group_code  varchar(32) NOT NULL,
  group_label varchar(64) NOT NULL,
  group_sort  integer NOT NULL DEFAULT 0,
  sort        integer NOT NULL DEFAULT 0,
  admin_only  boolean NOT NULL DEFAULT false,
  visible     boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

INSERT INTO app_menu
  (code, path, label, group_code, group_label, group_sort, sort, admin_only)
VALUES
  ('overview.brief',        '/brief',           '每日简报',   'overview', '总览',     10, 10, false),
  ('stocks.signals',        '/signals',         '选股榜单',   'stocks',   '股票研究', 20, 10, false),
  ('stocks.watchlist',      '/watchlist',       '自选股',     'stocks',   '股票研究', 20, 20, false),
  ('stocks.kline-training', '/kline-training',  'K 线训练',   'stocks',   '股票研究', 20, 30, false),
  ('stocks.decision',       '/decision',        '决策仪表盘', 'stocks',   '股票研究', 20, 40, false),
  ('stocks.ai-review',      '/ai-review',       'AI 复盘看板', 'stocks',  '股票研究', 20, 50, false),
  ('stocks.agent',          '/agent',           '智能问股',   'stocks',   '股票研究', 20, 60, false),
  ('strategy.factors',      '/factors',         '因子管理',   'strategy', '策略研究', 30, 10, false),
  ('strategy.strategy',     '/strategy',        '策略配置',   'strategy', '策略研究', 30, 20, false),
  ('strategy.backtest',     '/backtest',        '回测报告',   'strategy', '策略研究', 30, 30, false),
  ('strategy.portfolio',    '/portfolio',       '模拟组合',   'strategy', '策略研究', 30, 40, false),
  ('strategy.research',     '/research',        '研究笔记',   'strategy', '策略研究', 30, 50, false),
  ('market.market',         '/market',          '市场分析',   'market',   '市场复盘', 40, 10, false),
  ('market.volume',         '/market-volume',   '市场量能',   'market',   '市场复盘', 40, 20, false),
  ('market.replay',         '/replay',          '复盘归因',   'market',   '市场复盘', 40, 30, false),
  ('market.social',         '/social',          '社区舆情',   'market',   '市场复盘', 40, 40, false),
  ('tasks.workbench',       '/workbench',       '任务配置',   'tasks',    '任务管理', 50, 10, false),
  ('tasks.tasks',           '/tasks',           '执行中心',   'tasks',    '任务管理', 50, 20, false),
  ('tasks.data-quality',    '/data-quality',    '数据质量',   'tasks',    '任务管理', 50, 30, false),
  ('tasks.alerts',          '/alerts',          '提醒中心',   'tasks',    '任务管理', 50, 40, false),
  ('admin.users',           '/admin/users',     '用户管理',   'admin',    '系统管理', 90, 10, true),
  ('admin.roles',           '/admin/roles',     '角色管理',   'admin',    '系统管理', 90, 20, true),
  ('admin.menus',           '/admin/menus',     '菜单管理',   'admin',    '系统管理', 90, 30, true)
ON CONFLICT (code) DO UPDATE SET
  path = EXCLUDED.path,
  label = EXCLUDED.label,
  group_code = EXCLUDED.group_code,
  group_label = EXCLUDED.group_label,
  group_sort = EXCLUDED.group_sort,
  sort = EXCLUDED.sort,
  admin_only = EXCLUDED.admin_only,
  updated_at = now();

CREATE TABLE IF NOT EXISTS app_role_menu (
  role_id bigint NOT NULL REFERENCES app_role(role_id) ON DELETE CASCADE,
  menu_id bigint NOT NULL REFERENCES app_menu(menu_id) ON DELETE CASCADE,
  PRIMARY KEY (role_id, menu_id)
);

INSERT INTO app_role_menu (role_id, menu_id)
SELECT r.role_id, m.menu_id
FROM app_role r CROSS JOIN app_menu m
WHERE r.code = 'super_admin'
ON CONFLICT DO NOTHING;

INSERT INTO app_role_menu (role_id, menu_id)
SELECT r.role_id, m.menu_id
FROM app_role r CROSS JOIN app_menu m
WHERE r.code = 'default' AND NOT m.admin_only AND m.group_code <> 'tasks'
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS app_session (
  token_hash   char(64) PRIMARY KEY,
  user_id      bigint NOT NULL REFERENCES app_user(user_id) ON DELETE CASCADE,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_app_session_user ON app_session (user_id, expires_at DESC);

CREATE TABLE IF NOT EXISTS app_audit_log (
  log_id        bigserial PRIMARY KEY,
  actor_user_id bigint REFERENCES app_user(user_id) ON DELETE SET NULL,
  action        varchar(48) NOT NULL,
  target        varchar(64) NOT NULL DEFAULT '',
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_app_audit_created ON app_audit_log (created_at DESC);

CREATE TABLE IF NOT EXISTS user_preference (
  user_id    bigint PRIMARY KEY REFERENCES app_user(user_id) ON DELETE CASCADE,
  settings   jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- 个人数据归属（NULL = 存量待认领，或系统生成）
ALTER TABLE strategy_config  ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES app_user(user_id);
ALTER TABLE watchlist_group  ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES app_user(user_id);
ALTER TABLE research_note    ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES app_user(user_id);
ALTER TABLE social_watch     ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES app_user(user_id);
ALTER TABLE llm_feedback     ADD COLUMN IF NOT EXISTS owner_id bigint REFERENCES app_user(user_id);
CREATE INDEX IF NOT EXISTS idx_strategy_config_owner ON strategy_config (owner_id);
CREATE INDEX IF NOT EXISTS idx_watchlist_group_owner ON watchlist_group (owner_id);
CREATE INDEX IF NOT EXISTS idx_research_note_owner ON research_note (owner_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_llm_feedback_owner ON llm_feedback (owner_id);

-- 同名 active 策略改为「每用户内唯一」
DROP INDEX IF EXISTS uq_strategy_config_active_name;
CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_config_active_owner_name
  ON strategy_config (owner_id, name)
  WHERE status = 'active';

-- 自选分组改为「每用户内唯一」
ALTER TABLE watchlist_group DROP CONSTRAINT IF EXISTS watchlist_group_name_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_watchlist_group_owner_name
  ON watchlist_group (owner_id, name);

-- LLM 反馈：同一分析每个用户至多一条
ALTER TABLE llm_feedback DROP CONSTRAINT IF EXISTS llm_feedback_analysis_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_llm_feedback_owner_analysis
  ON llm_feedback (owner_id, analysis_id);

-- 同一博主可被多人监听：改为代理主键 + (owner, platform, author) 唯一
ALTER TABLE social_watch ADD COLUMN IF NOT EXISTS watch_id bigserial;
ALTER TABLE social_watch DROP CONSTRAINT IF EXISTS social_watch_pkey;
ALTER TABLE social_watch ADD CONSTRAINT social_watch_pkey PRIMARY KEY (watch_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_social_watch_owner_author
  ON social_watch (owner_id, platform, author_id);
