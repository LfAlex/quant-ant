# 72: 正文与观点抽取、一帖多股标注、舆情因子验证

**What to build:** 把社区数据从「排行榜」推进到「可检验的研究输入」：按需抓帖子完整正文、
解析一帖涉及的多个股票、接已有 LLM 链路抽多空观点，并把两个舆情因子注册进因子注册表跑 IC/分层
检验——**有效或无效都算结论**，无效就不进策略。

**Blocked by:** 69（评分）、71（展示挂载点）、64（LLM 主导分析与回主键验证链路）

**Status:** done（2026-12-05；两因子诊断未通过，显式不进策略）
**Triage:** ready-for-agent

## 背景

前五票交付的是「谁在讨论、讨论多少」，属于元数据层。本票才碰内容，因此请求量与存储量约为
前三票的 3 倍，**必须先有明确的消费需求再开**，不要为了存文本而存文本。

需要提前说清的一个判断：社区讨论是**噪声极强的散户情绪**。妖股炒作期讨论量暴涨，往往对应风险
而不是机会。所以因子验证是本票的硬验收，不是可选项——跑不出 IC 与分层结论就等于白做。

另：票 69 真实数据抽查（2026-11-27）发现同作者短时同标题连发（002594.SZ 07:40 / 07:42 /
08:13 三帖同标题）、以及同一标题跨两只股重发。因此正文补采与观点抽取前必须先做
「同作者 + 时间窗 + 标题」去重，否则 LLM 调用量与因子值都会被刷屏帖放大；
现有样本量护栏只按帖子数，挡不住这种噪声。

## 改动点

### 1. 正文详情采集（限额）

`providers/*` 增 `post_detail(post_id)`，只补采**进入 Top 作者时间线或高互动**的帖子，
不回补历史全量。复用票 67 的限速与熔断；正文与原列表行合并，`raw` 保留原始响应。

### 2. 一帖多股标注

```sql
CREATE TABLE IF NOT EXISTS social_post_symbol (
  platform   varchar(16) NOT NULL,
  post_id    varchar(64) NOT NULL,
  symbol     varchar(16) NOT NULL,
  confidence real NOT NULL DEFAULT 1.0,
  source     varchar(16) NOT NULL,   -- attr / tag / title
  PRIMARY KEY (platform, post_id, symbol)
);
```

来源优先级：淘股吧 `ztGnAttr` / `contentStock` 属性 → 标题与正文里的 `$股票$` 式标签 →
标题明文匹配股票名。低置信（`source='title'`）的标注**不进因子计算**，只用于页面检索。

### 3. LLM 观点抽取

接 `quant/llm/` 与票 64 的回主键验证：对每篇正文抽 `stance`（看多/看空/中性）、
`horizon`（短线/波段）、`theme`，结果落 `llm_analysis`，保留原文引用。
沿用现有开关（默认关闭），不做自动批量调用。

### 4. 两个舆情因子

注册进 `factor_registry`：

- `social_heat_rank`：个股近 5 日讨论量在横截面的分位。
- `social_author_mention`：是否被评分 Top N 的作者提及（0/1 或计数）。

用现有 `factor_diagnostics`（票 14）跑 IC、分层单调性、衰减与参数高原；
**PIT 只用 `published_at`**，避免把盘后帖子算进当日盘前信号。

### 5. 分区评估

若正文量上来导致 `social_post` 查询变慢，评估按月 `PARTITION BY RANGE (published_at)` 的迁移；
票 67 刻意没分区，迁移方案与回退路径写进本票「实现」小节。

## 非目标

- 不做评论区采集（风控最严、噪声最大）。
- 不做实时舆情告警或推送。
- 不把观点抽取结果直接当买卖信号。
- 不因因子无效而强行调权凑显著性；如实记录结论并保留数据供后续研究。

## 验收

- [x] 正文补采只覆盖白名单帖子，请求数有上限且可配置，重跑幂等。
- [x] `social_post_symbol` 中 `source` 分布合理；低置信标注不进入因子计算，有测试断言。
- [x] LLM 抽取项能回主键到原文，且默认关闭时无任何调用。
- [x] 两个因子在因子注册表可见，IC / 分层 / 衰减报告产出（有效或无效均记录明确结论）。
- [x] 因子计算无前视：构造盘后发布的帖子，验证其不影响当日盘前截面值。
- [x] 若因子结论为无效，在报告与本票「实现」里写明，不进任何策略版本。

## 实现（2026-12-05）

### 落库与迁移

- `scripts/migrate_social_content_20261205.sql`（同时并入 `bootstrap_db.sql`）：
  `social_post` 增加 `detail_status/detail_fetched_at/detail_error`；
  新增 `social_post_symbol`（一帖多股，`source ∈ attr/tag/title`）与 `social_post_analysis`。
- 正文一旦 `detail_status='ok'`，列表层 `store_posts` 不再用摘要覆盖正文（`CASE` 守卫）。

### 正文补采

- `TaogubaProvider.post_detail`：解析 `/a/{short}` 的 `article-text p_coten` 容器，
  `stockName=` 与 `name='T...'` 作为 tag 来源；`ThsProvider.post_detail`：
  公开 `post/info/get` 的完整 content，`data-hx-tag="stock"` 作为 attr 来源。
- `quant/data/social/content.py`：白名单 = Top 作者（最新评分 rank ≤ N）或互动阈值；
  同作者 + 6 小时窗 + 标题归一化去重，组内取互动最高者为代表；`limit` 只限制真正发出的请求。
  每个目标先落 `social_fetch_attempt(target_kind='post')`，当天重跑跳过（成功/失败/空/跳过均留痕）。
- 标题匹配（`source='title'`）只用于页面检索；因子面板 SQL 显式 `source <> 'title'`。

### LLM 观点

- 新增 `quant/data/social/opinion.py`，默认关闭（`QUANT_SOCIAL_OPINION_ENABLED` 默认假），
  关闭时在查库前返回 `disabled`，零网络调用。需要 `DEEPSEEK_API_KEY` 才可用。
- **与设计偏差**：结果落新表 `social_post_analysis` 而非 `llm_analysis`。`llm_analysis`
  以 `(trade_date, symbol, model, evidence_hash)` 为主键且被决策卡按 symbol 消费，逐帖观点
  写进去会污染决策卡查询；新表按 `(platform, post_id, model, content_hash)` 缓存，互不影响。
- `quote` 必须逐字出现在正文中，否则记 `quote_mismatch` 并保留原引用供回查。

### 因子与诊断

- `quant/factor/factors/social.py`：`social_heat_rank`（近 5 日讨论量，零讨论为 NaN，
  在有讨论的股票内做横截面 pct rank）、`social_author_mention`（Top-50 作者提及 0/1，
  无社区数据日为 NaN）。
- `DefaultBackend._social_panels` 按「首个 09:30 晚于 published_at 的交易日」落点，
  预热 15 个自然日供 5 日滚动；标题来源在 SQL 层排除。
- 本机真实数据覆盖率：帖子 5,535（2026-11-06~12-04），有效因子截面 8 个交易日
  （11-25~12-04），正文成功 45 篇（Taoguba 42 / THS 3），观点抽取因无密钥保持禁用。
- 诊断结论（`data/reports/ticket72/social_ic.json`）：
  - `social_heat_rank`：IC 均值 -0.0653、IR -0.407、7 期，方向为负且样本不足；
  - `social_author_mention`：IC 均值 +0.0222、IR 0.299、6 期，多日近似常量、5 日衰减转负；
  - **两因子均判为无效/未验证，不加入任何策略的 factor_names**；注册保留用于日更观察，
    待社区数据积累到足够截面后按本票流程复验。
  - 二元因子的十档分层会被 `qcut` 合并，报告以 IC/衰减与 0-1 分组次日收益为主。

### 分区评估

当前 `social_post` 5.5k 行、查询走 `(platform, published_at)` 索引，未触发慢查询，暂不迁移分区。
若行数超过百万或 `social_post_symbol` 联结查询变慢，再按 `published_at` 月分区迁移；
迁移前需同时迁移 `social_post_symbol/social_post_analysis` 的外键式查询路径并保留回退脚本。
