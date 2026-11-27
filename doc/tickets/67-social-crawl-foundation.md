# 67: 社区采集基座（淘股吧 discover 打通 + Transport 双后端契约 + 三表）

**What to build:** 建立社区舆情采集的最小垂直切片：从「活跃个股」出发，抓淘股吧个股讨论页（服务端直出
`var coolAttr = [...]`），解析为统一的帖子模型落库，并把每次采集作为台账记录下来。本票只做**发现阶段**
和**传输层契约**，不碰粉丝数、不打分、不做页面，也不抓同花顺。

**Blocked by:** 62（provider/runner/attempt 三态范式可直接复用）、33（新鲜度门禁写法）

**Status:** done（2026-11-27）
**Triage:** ready-for-agent

## 背景

实测结论（2026-11-27，勿凭记忆推翻）：

- 淘股吧已迁站，`taoguba.com.cn/stock/{code}` 返回 **404**，现域名为 `tgb.cn`。
- 个股讨论页 `tgb.cn/quotes/{sh|sz}{code}?page=N` 返回 200，**服务端直出** `var coolAttr = [...]`，
  单页 20 条，字段含 `rID / userID / userName / subject / body / actionDate / viewNum / replyNum /
  usefulNum / auth / userTitle / ztGnAttr`。**无需登录即可解析**。
- `totalFansNum` 字段存在但**匿名访问恒为 0**，是占位符不是真值 → 本票一律落 `NULL`，留票 68 解决。
- 同花顺 `t.10jqka.com.cn/guba/{code}/` 虽 200，但为 Vue+axios 渲染，HTML 无帖子数据 → 本票不做。

设计全文见 `../design/社区舆情采集设计.md`。

## 改动点

### 1. DDL（`scripts/bootstrap_db.sql` 末尾追加）

三张表，命名对齐 `news_item` / `news_fetch_attempt` 的单数风格：

```sql
CREATE TABLE IF NOT EXISTS social_post (
  id           bigserial PRIMARY KEY,
  platform     varchar(16) NOT NULL,      -- taoguba / ths
  post_id      varchar(64) NOT NULL,
  author_id    varchar(64) NOT NULL,
  symbol       varchar(16),               -- 主关联股票；大盘帖为 NULL
  title        text,
  body         text,                      -- 列表层常被截断，原样存
  url          text NOT NULL,
  published_at timestamptz NOT NULL,      -- 帖子自身时间，PIT 唯一依据
  crawled_at   timestamptz NOT NULL DEFAULT now(),
  view_count   integer,
  reply_count  integer,
  useful_count integer,
  is_pinned    boolean NOT NULL DEFAULT false,
  content_hash varchar(64) NOT NULL,
  raw          jsonb NOT NULL DEFAULT '{}'::jsonb,
  code_version varchar(64),
  UNIQUE (platform, post_id)
);
CREATE INDEX IF NOT EXISTS idx_social_post_symbol_pub ON social_post (symbol, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_post_author_pub ON social_post (author_id, published_at DESC);

CREATE TABLE IF NOT EXISTS social_author (
  id            bigserial PRIMARY KEY,
  platform      varchar(16) NOT NULL,
  author_id     varchar(64) NOT NULL,
  name          text NOT NULL,
  profile_url   text,
  auth_level    text,
  latest_fans   integer,                  -- NULL = 未知，禁止写 0
  first_seen_at timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (platform, author_id)
);

CREATE TABLE IF NOT EXISTS social_fetch_attempt (
  platform      varchar(16) NOT NULL,
  target_kind   varchar(16) NOT NULL,     -- quotes / timeline / profile / rank
  target_id     varchar(64) NOT NULL,     -- 股票代码或作者 ID
  provider      varchar(16) NOT NULL,
  biz_date      date NOT NULL,
  status        varchar(16) NOT NULL,     -- ok / empty / failed / skipped
  error_kind    varchar(16),              -- blocked / parse / network / auth
  http_status   integer,
  items         integer NOT NULL DEFAULT 0,
  duration_ms   integer,
  code_version  varchar(64),
  detail        jsonb,
  attempted_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (platform, target_kind, target_id, biz_date)
);
```

**不分区**。日均约 2k 行，PG 无压力；分区留到票 72 评估正文体量后再做，避免本票引入迁移风险。

### 2. 新包 `quant/data/social/`

对齐 `quant/data/news/` 的文件切法：

- `base.py`：`SocialPost` / `AuthorMeta` / `FetchOutcome` 类型，`SOCIAL_STATUSES`
  （ok/empty/failed/skipped）、`ERROR_KINDS`（blocked/parse/network/auth）、`dedupe_hash`、
  时间窗工具。**三条口径写进类型与断言**：PIT 只看 `published_at`；空 ≠ 没抓；未知 ≠ 0。
- `transport.py`：`HttpTransport`（基于已有 `curl_cffi`，`impersonate="chrome"`，零新增依赖）、
  `RateLimiter`（按域名令牌桶）、失败分类器（429/403/验证码页 → `blocked`，结构不匹配 → `parse`，
  超时/5xx → `network`）。`BrowserTransport` 本票只留 Protocol 占位，票 70 实现。
- `providers/taoguba.py`：`coolAttr` 正则提取 + 字段映射，走 `HttpTransport`。
- `providers/__init__.py`：`build_providers(platform)` 工厂，未知平台返回空（对齐票 62 的 `build_providers`）。
- `runner.py`：`run_social_discover(...)` 编排、断点续跑、连续失败熔断，返回 `SocialRunReport`
  （ok/empty/failed/skipped 计数 + failures）。
- `store.py`：`store_posts`（按 `(platform, post_id)` 幂等）、`record_attempt`（同主键 upsert）、
  `load_posts`（PIT 过滤在 SQL 层）、`upsert_author_seen`（从帖子反推作者，只更新 `last_seen_at`）。

### 3. 抓取脚本 `scripts/ingest_social.py`

对齐 `scripts/ingest_news.py` 的 CLI 形态：`--platform taoguba --symbols 000001,300750 --pages 3
--biz-date YYYY-MM-DD --resume --dry-run`。股票池默认取「当日成交额 Top 60 ∩ 自选/持仓」，
不足时退化为成交额 Top N。

### 4. 配置（`quant/core/config.py` + `.env.example`）

`social_crawl_enabled`（**默认 false**）、`social_taoguba_qps`（默认 0.5）、
`social_crawl_window`（默认 `08:00-23:30`）、`social_symbols_limit`（默认 60）。

### 5. 契约测试 fixture

`tests/social/fixtures/taoguba_quotes_sz000001.html`：录制一份真实响应体（含完整 `coolAttr`），
测试经 `Transport` 注入读取，**不触网**。同时录一份 404 页与一份改版后的变体用于失败分支。

## 非目标

- 不抓同花顺（票 70）。
- 不取粉丝数（票 68），`totalFansNum` 一律落 `NULL`。
- 不做博主评分（票 69）、不做 API/前端（票 71）。
- 不抓帖子详情页正文，只存列表层已有的标题与截断正文（票 72）。
- 不做多账号、代理池、验证码识别——用户明确只用公开页面。

## 验收

- [ ] 60 只活跃股 × 3 页 discover 跑通，总耗时 < 10 分钟（0.5 QPS 下约 6 分钟）。
- [ ] `social_fetch_attempt` 中 `ok` 与 `empty` 可区分：人为构造一只零讨论股，落 `empty` 而非 `failed`。
- [ ] `totalFansNum=0` 的帖子落库后 `latest_fans IS NULL`，并有一条测试断言「不写 0」。
- [ ] 站点返回 404/改版时，`error_kind` 落在 `parse` 或 `network`，进程不抛异常，其余目标继续。
- [ ] 连续 5 次 `blocked` 触发熔断，剩余目标记 `skipped`，报告里 `failed` 不膨胀。
- [ ] 同一 `--biz-date` 重跑两次，`social_post` 行数不变（幂等）。
- [ ] 全部 provider 测试跑 fixture，断网可过。

## 实现（2026-11-27）

- 三个接缝各自 TDD 红灯→绿灯，共 29 个测试：`tests/test_ticket67_social.py`（离线 fixture 解析）、
  `test_ticket67_social_store.py`（真实 PG 独立 schema）、`test_ticket67_social_runner.py`（编排）、
  `test_ticket67_social_cli.py`（股票池与时间窗）。
- DDL 追加到 `scripts/bootstrap_db.sql` 的 `-- === P7 社区舆情 ===` 段并已应用到本机 PG。
- 新增包 `quant/data/social/`（base / transport / providers / runner / store / pool），
  配置 8 个 `social_*` 字段，脚本 `scripts/ingest_social.py`。
- Provider 用 `json.JSONDecoder().raw_decode` 解 `coolAttr`，比正则稳；帖子 URL 按 `rType` 分两类：
  `W` → `shuo.tgb.cn/shuo/toViewShuo?shuoID={rID}`，其余 → `tgb.cn/a/{newTopicID}`。
- 动态 SQL 统一用 `psycopg.sql.SQL(...).format(...)` 组合，避免票 62 遗留的 f-string SQL 类型告警。

### 与票面描述的偏差（记录原因）

- **股票池金额来源**：Parquet 跨年 schema 不一致（`tradestatus` 缺列），DuckDB 需
  `union_by_name=true` + `filename=true` 正则提 symbol；读不到时降级到 `stock` 表兜底，脚本不会空跑。
- **动态 SQL**：改用可组合 SQL 而非 f-string，类型检查 0 error。
- **未分区**：与票面一致，留到票 72 评估。

### 验证

- `ruff check` / `pyright` 均 0 error；`pytest tests/test_ticket67_*.py` 29 passed。
- 真实站点 dry-run 冒烟：`--platforms taoguba --symbols 000001.SZ --pages 1` → ok 1 / blocked 0 / 0.6s。
- 3 天回溯窗口下该股只命中 1 帖（页面其余帖子更早），符合 PIT 过滤预期；窗口可用
  `QUANT_SOCIAL_LOOKBACK_DAYS` 调整。

### 真实采集回归（2026-11-27 15:07）

首次**真实落库**（不再 dry-run）立刻暴露离线 fixture 没覆盖的缺陷：淘股吧 `subject`/`body`
里带 NUL（`\x00`），`store_posts` 的 `executemany` 抛
`psycopg.DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes` 并整批回滚。

- 修复：`base.py` 新增 `strip_nul()` / `sanitize_value()`；`clean_text` 与
  `SocialPost.__post_init__` 统一清洗所有文本字段及嵌套 `raw`，`store.py` 的 Jsonb
  写入再做一次兜底。新增 2 个回归测试（`tests/test_ticket67_social_store.py`）。
- 验证：社区测试 69 passed、ruff / pyright 0 error；重跑 5 只股 × 2 页 →
  抓回 100 条、新入库 97 条、5/5 ok、0 failed、0 blocked。
