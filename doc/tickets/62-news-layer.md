# 62: 新闻/公告层（W3：多源抓取 + 去重 + PIT 新鲜度）

**What to build:** 新增新闻/公告存储与多源抓取：`news_item` 表存标题/摘要/来源/发布时间/URL/去重哈希，
按 `published_at` 做 PIT 过滤，多源结果按 URL/内容哈希去重；抓取失败或未配置 key 只降级、不阻断日终链路。
本票只提供"可被消费的事实队列"，不做情绪打分、不做 LLM 解读（票 64）。

**Blocked by:** 23（日终链路）、33（新鲜度门禁范式）、58/59（尝试台账与门禁写法可复用）

**Status:** done（2026-11-12）

## 背景与吸收来源

参考 `ZhuLinsen/daily_stock_analysis`：新闻搜索多源（SerpAPI / Tavily / 博查 / SearXNG …）自动
fallback、结果去重、失败不影响主报告。我们已有的原则更严格：**PIT 不可前视**、**空结果与没抓过必须
可区分**（票 59 教训）——新闻层从一开始就按这两条建。

## 改动点

### 1. DDL（`scripts/bootstrap_db.sql` 末尾追加）

```sql
CREATE TABLE IF NOT EXISTS news_item (
  news_id      bigserial PRIMARY KEY,
  symbol       varchar(16),              -- NULL = 市场级新闻
  kind         varchar(16) NOT NULL,     -- news/announcement
  provider     varchar(24) NOT NULL,     -- serpapi/searxng/bocha/tavily
  source       varchar(64),              -- 媒体/交易所名
  title        text NOT NULL,
  summary      text,
  url          text,
  published_at timestamptz NOT NULL,     -- 数据自身时间（PIT 依据）
  fetched_at   timestamptz NOT NULL DEFAULT now(),
  dedupe_hash  varchar(64) NOT NULL,     -- sha256(规范化 URL) 或 sha256(title|published_at)
  raw          jsonb NOT NULL DEFAULT '{}'::jsonb,
  code_version varchar(64),
  UNIQUE (dedupe_hash)
);
CREATE INDEX IF NOT EXISTS idx_news_symbol_pub ON news_item (symbol, published_at DESC);
CREATE INDEX IF NOT EXISTS idx_news_pub ON news_item (published_at DESC);

-- 抓取尝试台账（对齐票 59：空结果与没抓过必须能区分）
CREATE TABLE IF NOT EXISTS news_fetch_attempt (
  id          bigserial PRIMARY KEY,
  scope       varchar(16) NOT NULL,      -- symbol/market
  symbol      varchar(16),               -- scope=market 时为空
  provider    varchar(24) NOT NULL,
  status      varchar(16) NOT NULL,      -- ok/empty/failed/skipped
  item_rows   integer NOT NULL DEFAULT 0,
  since_ts    timestamptz,
  until_ts    timestamptz,
  duration_ms integer,
  error       text,
  batch       varchar(64),
  code_version varchar(64),
  attempted_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_news_attempt_key
  ON news_fetch_attempt (scope, coalesce(symbol, ''), provider, until_ts);
```

### 2. 新包 `quant/data/news/`

| 模块 | 内容 |
|---|---|
| `base.py` | `NewsItem` dataclass（口径与 DDL 对齐）；`NewsProvider` Protocol：`name`、`configured`、`fetch(symbol, name, since, until, limit) -> list[NewsItem]`；`SourceBanned` 复用现有异常语义 |
| `providers.py` | `SerpApiProvider`、`SearXngProvider`、`BochaProvider`、`TavilyProvider`；全部默认关闭，key/base URL 只读配置；HTTP 用 `urllib` + 5s 超时；返回体解析失败 → `failed`，不抛给调用方 |
| `store.py` | `store_items(conn, items)` 按 `dedupe_hash` `ON CONFLICT DO NOTHING`；`load_news(conn, symbol, since, until, limit)` 只返回 `published_at <= until`（PIT）；`record_attempt` / `load_attempts` |
| `gate.py` | `news_freshness(conn, trade_date)`：按 provider/scope 汇总 `ok/empty/failed/skipped` 与最近 `fetched_at`；输出 pass/warn/fail 三态（对齐票 58/59 门禁口径） |

去重规则：优先 `sha256(规范化 URL)`（去 utm 参数、统一小写 host）；无 URL 时
`sha256(title.strip() + "|" + published_at.isoformat())`。跨 provider 同一条只留先写入的一行，`provider`
记首个来源。

### 3. 抓取脚本 `scripts/ingest_news.py`

- 参数：`--date`（默认最近交易日）、`--symbols 600519.SH,...` 或 `--all`、`--since`（默认 date-3 天）、
  `--providers serpapi,searxng`、`--limit 20`、`--resume`、`--dry-run`。
- 每 `(scope, symbol, provider, until)` 写尝试台账；`empty` 与 `failed` 分开；连续 N 次 `failed` 熔断该
  provider 本轮（写 `skipped`，不把整批标成失败）。
- 退出码：0 正常；2 有 `failed`/`empty` 占比超阈值（报告用）；3 全部 provider 未配置（不视为故障，正常跳过）。
- 公告：本期以搜索源拼 `"<名称> 公告"` 为主；交易所公告直爬不在本票范围（避免新增反爬维护面）。

### 4. 配置（`quant/core/config.py` + `.env.example`）

`QUANT_NEWS_PROVIDERS`（默认空=全关）、`QUANT_SERPAPI_KEY`、`QUANT_SEARXNG_BASE_URL`、
`QUANT_BOCHA_KEY`、`QUANT_TAVILY_KEY`、`QUANT_NEWS_LOOKBACK_DAYS=3`、`QUANT_NEWS_MAX_ITEMS=20`。
密钥只读环境变量，不落库、不进日志。

### 5. 接入

- `quant/pipeline/daily.py`：`ingest` 之后增加 `news` 步（`SOFT_FAILURE`，默认开启但无 provider 时直接
  `skipped`），只抓当日日期分片的标的（`--symbols` 由信号池/自选池给出）；失败只 `warn`。
- `scripts/check_freshness.py`：增加 `--news` 开关，输出新闻门禁三态并纳入告警。
- API：`GET /api/news?symbol=&since=&until=&limit=`（PIT 过滤在 SQL 层完成）。
- 票 61 仪表盘的 `news` 字段与票 64 的证据包从这里取；**没有数据就为空，不伪造**。

## 非目标

- 不做情绪/舆情评分、不做事件抽取、不接社交平台。
- 不改变选股/回测：新闻只进入展示与 LLM 分析层。
- 不做全文抓取与正文清洗（标题+摘要+URL 足够）。

## 验收

- [x] 所有 provider 未配置：脚本退出码 3，零网络调用；日终 `news` 步 `skipped`
- [x] 抓取失败/超时只记 `failed`，不影响后续交易日与其它 provider；连续失败熔断生效
- [x] 同一新闻跨 provider 只落一行（`dedupe_hash` 唯一）；URL 变体（utm/trailing slash）被归一
- [x] `load_news(until=T)` 不返回 `published_at > T` 的行（PIT 单测）
- [x] `empty` 与 `failed` 在台账与门禁里可区分；门禁三态可复现
- [x] 真实运行一次已配置的 provider（若环境无 key，用录制响应体走解析路径，并在票内记录限制）
- [x] `tests/test_ticket62_news.py`：去重、PIT、台账三态、provider 解析（录制响应）、API；不使用
      MagicMock 伪造响应形状（沿用票 59 验收 9）

## 实现（2026-11-12）

| 模块 | 内容 |
|---|---|
| `quant/data/news/base.py` | `NewsItem`（`published_at` 强制带时区，naive 按 Asia/Shanghai）、`FetchOutcome`（`ok` 但 0 条自动降为 `empty`）、`NewsAttempt`、`normalize_url`、`dedupe_hash` |
| `quant/data/news/providers.py` | SerpAPI / SearXNG / 博查 / Tavily 四源；`Transport` 协议把 HTTP 收在一处（测试注入录制字节）；解析失败一律 `FetchOutcome(status="failed")`，不向调用方抛异常；本地再按 `[since, until]` 过滤，PIT 不依赖 provider 的 time_range |
| `quant/data/news/store.py` | `store_items`（`ON CONFLICT (dedupe_hash) DO NOTHING`，跨源只留首写 provider）、`load_news` / `load_news_by_symbols`（PIT 在 SQL 层，后者用窗口函数按标的截断）、`record_attempt`（表达式唯一索引 `(scope, coalesce(symbol,''), provider, until_ts)` 上 upsert）、`load_attempts`（`until_ts` 右开窗口，修掉旧 `[start, end)` 把当日尝试全查空的问题） |
| `quant/data/news/gate.py` | `news_freshness` 三态：无尝试 → fail；全部 failed → fail；仅 empty → warn；全部 skipped → warn；空/失败占比超阈值 → warn；其余 pass |
| `quant/data/news/runner.py` | 脚本与日终共用的抓取编排：逐 `(scope, symbol, provider, until)` 落台账；连续失败达阈值熔断该 provider，其余组合记 `skipped`；`resume` 跳过 ok/empty/skipped（failed 会重试）；`dry_run` 不写库 |
| `scripts/ingest_news.py` | 参数与退出码见上；**先装配 provider 再开库**：全部未配置直接退出 3，零网络、零 DB |
| `quant/core/config.py` / `.env.example` | `news_providers` 支持逗号分隔（`NoDecode` + before-validator）；四个源的 key/base URL 与 lookback/limit；密钥只读环境变量 |
| `quant/pipeline/daily.py` / `backend.py` | `news` 步列入 `SOFT_FAILURE`；无 provider / 开关关闭 → `skipped`；有 provider 时只抓当日信号池标的，`failed` 或门禁 fail 只置 `warn` |
| `quant/reporting/decision.py` | 卡片 `evidence["news"]` + `source_refs`（`news_item:{dedupe_hash}`）；PIT 到当日 23:59:59；**只有真实行才从 `missing` 摘掉 `news`** |
| `quant/api/schemas.py` / `repository.py` / `app.py` | `GET /api/news?symbol=&since=&until=&limit=`；`since > until` 直接 422，不下探仓储 |
| `quant/pipeline/freshness.py` / `scripts/check_freshness.py` | `check_freshness(include_news=False)` 默认不查；CLI `--news` 显式开启，未配置 provider 时告警并跳过（未启用 ≠ 通过） |

### 与票面描述的偏差（记录原因）

- **`news` 步放在 `publish` 之后，不是 `ingest` 之后**：本步的标的范围取当日 `strategy_signal` 池，
  放在 `publish` 前只能抓全市场或自选池，成本与相关性都不对。链路顺序：
  `ingest→cross_check→adjust→factors→signals→publish→news→confirm→hit_tracking→decision→delivery`。
- **新闻门禁默认不进入 `check_freshness` 总检**：无 provider 是当前默认部署形态，默认把它算 fail 会让
  每天的体检永久红。CLI 用 `--news` 显式开启；日终链路的 `news` 步详情里始终带 `gate`。
- **公告仅走搜索源**（`"<名称> 公告"`），不直爬交易所，符合票面非目标。

### 验证

- `tests/test_ticket62_news.py` **32 项通过**（真 PG 隔离 schema；provider 用录制响应体经 `Transport` 注入，
  不用 MagicMock）：URL 归一/去重哈希、naive 时区、四源解析与窗口外丢弃、503 与非 JSON → failed、跨源只落一行、
  PIT 上界、按标的截断、台账 upsert 与右开窗口、熔断/续跑/failed 重试/dry-run、门禁 pass/warn/fail 六种分支、
  CLI 退出码 3 与完整跑、`/api/news` 正常与 422。
- 回归：`test_ticket23`（11 步编排）、`test_ticket24`（调度）、`test_ticket25`（API）、`test_ticket33`（新鲜度）、
  `test_ticket58`、`test_ticket60_notify`、`test_ticket61_decision` 全通过；`ruff check` / `ruff format` 干净。
- 真实环境（开发库）：`news_item` / `news_fetch_attempt` DDL 已应用到 dev DB；门禁在 2026-11-11 上如实给出
  `fail`（`当日没有任何抓取尝试，新闻层未经检验`）；无 key 时 CLI 退出码 **3**，日志明确提示缺配置，未发起任何网络请求。

### 已知限制

- **未做真实 provider 联网抓取**：本机 `.env` 未配置任何新闻源 key（默认全关）。解析路径用四家真实响应体的
  录制样本覆盖；拿到 key 后跑 `scripts/ingest_news.py --all --resume` 即可产出首批真实台账与门禁结论。
- 新闻只进展示与票 64 的 LLM 证据包，不参与选股、回测与撮合（票面非目标）。
