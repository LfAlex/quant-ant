# 69: 博主评分（三档降级 + 命中广度冷启动 + 可解释）

**What to build:** 按日计算 `social_author_score`，产出「值得跟踪的博主榜」。核心要解决**冷启动**：
粉丝数拿不到时，用「命中广度」——近 30 天出现在多少只不同个股讨论中——作为主信号。
评分必须可解释，避免「只有 1 篇帖子却排第一」。

**Blocked by:** 68（作者维表 + 粉丝快照）

**Status:** done（2026-11-27）
**Triage:** ready-for-agent

## 背景

票 67/68 确认粉丝数是稀疏字段：榜单只覆盖头部，主页接口可能拿不到，列表字段恒 0。
如果评分直接 `0.35 * fans_pct`，大量真实活跃作者会一律 0 分。

另一个坑：单股吧里的高互动经常是吵架或刷屏，不能代表影响力。**跨多只强势股持续出现**才是
「在跟踪市场」的行为特征，所以 `breadth` 既进正式公式，也当冷启动主信号。

## 改动点

### 1. DDL

```sql
CREATE TABLE IF NOT EXISTS social_author_score (
  platform       varchar(16) NOT NULL,
  author_id      varchar(64) NOT NULL,
  score_date     date NOT NULL,
  score          real NOT NULL,
  fans_score     real,
  activity_score real,
  engage_score   real,
  breadth_score  real,
  rank           integer,
  tier           varchar(8) NOT NULL,     -- A / B / C，记录用了哪档
  detail         jsonb NOT NULL DEFAULT '{}'::jsonb,
  PRIMARY KEY (platform, author_id, score_date)
);
CREATE INDEX IF NOT EXISTS idx_social_author_score_rank
  ON social_author_score (platform, score_date, rank);
```

### 2. `quant/data/social/score.py`

四个分项，全部用**站内百分位**（跨站绝对值不可比）：

| 分项 | 定义 | 处理 |
|---|---|---|
| `fans_score` | `latest_fans` | 百分位 |
| `activity_score` | 近 30 天发帖数 | `log1p` → 百分位 |
| `engage_score` | 近 30 天 `view_count`/`reply_count` 中位数 | `log1p` → 百分位 |
| `breadth_score` | 近 30 天命中的**不同 symbol** 数 | `log1p` → 百分位 |

**三档降级**（`tier` 落库，便于回溯）：

- A 档（有粉丝数）：`0.35·fans + 0.25·activity + 0.20·engage + 0.20·breadth`
- B 档（无粉丝数，有榜单名次）：榜单名次反推百分位替 `fans_score`，其余同 A
- C 档（只有列表字段）：`0.45·breadth + 0.35·engage + 0.20·activity`

A 档公式来自原型设计稿（`../design/社区舆情采集设计.md` 第八节），此处保留权重作为决策记录。

### 3. 样本量护栏

`detail` 里存 `sample_posts` / `sample_symbols` / `tier` / 四个原始值。
`sample_posts < 3` 的作者**不参与百分位计算**，直接 `score = NULL` 且不进榜——
防止一篇爆款帖把陌生号顶到 Top 10。

### 4. 日频任务

`scripts/ingest_social.py --task score --date YYYY-MM-DD`；
按 `platform` 分别算分与排名，跨站不混排。`score_date` 幂等（重跑覆盖）。

### 5. 跟踪阶段入口

`runner.py` 预留 `run_social_track(...)`：读 `rank <= 150` 的作者，调 Provider 的 `timeline()`，
把新帖写回 `social_post`。**本票只做接口与调度骨架，不接真实 timeline 实现**（淘股吧主页需要票 68
录到的接口，同花顺需要票 70 的浏览器后端）。

## 非目标

- 不做跨站合并排名。
- 不做情绪打分、多空判断、观点抽取（票 72）。
- 不把评分当交易信号——是否入因子由票 72 的 IC 检验决定。

## 验收

- [ ] 人为构造「粉丝数为 NULL 但跨 8 只股活跃」的作者，其 C 档排名进入前 20，不被当成 0 分。
- [ ] 人为构造「只有 1 篇高阅读帖」的作者，`score IS NULL` 且不在榜单里。
- [ ] `detail` 中四个分项与 `tier` 齐全，任一高分作者都能还原出分数来源。
- [ ] 同一 `score_date` 重跑两次，行数不变、分数不变（确定性，无随机源）。
- [ ] 站内百分位：同一作者在两个平台的分数不直接比较，测试断言排名分别在各自 `platform` 内计算。

## 实现（2026-11-27）

- `quant/data/social/score.py`：`score_authors()` 四分项站内百分位 + A/B/C 三档降级，
  `tier` 落库；`sample_posts < 3` 直接 `score = NULL` 且不进榜；`detail` 存四个原始值、
  样本量与 tier，任一高分作者都能还原分数来源。
- DDL 追加 `social_author_score`（`scripts/bootstrap_db.sql` P7 段）并应用到本机 PG；
  `store.save_scores()` 按 `(platform, author_id, score_date)` 幂等覆盖，`load_scores()` 供 API 读取。
- CLI 新增 `scripts/ingest_social.py --task score --date YYYY-MM-DD`；按 platform 分别算分与
  排名，跨站不混排。
- `runner.run_social_track` 骨架：读 `rank <= 150` 的作者，Provider 无 `timeline()` 时记
  `unimplemented` 且**不发任何请求**（票 72 再接真实实现）。

### 验证

- `ruff check` / `pyright` 0 error；`tests/test_ticket69_social_score.py` 8 passed，
  逐项覆盖票面 5 条验收：C 档广度冷启动进前 20、单帖作者 `score IS NULL` 且不在榜、
  A/B 档口径、`detail` 四项齐全、同日重跑确定性、分平台排名。
- 票 67–71 社区测试合计 67 passed；前端全量 166 passed。
- 确定性由「真实 PG 独立 schema + 构造数据」验证，不是线上抽样。

### 真实数据复跑（2026-11-27 15:10）

- 97 帖 / 75 作者中，58 人仅 1 帖、14 人 2 帖被样本量护栏排除，仅 **3 人（≥3 帖）入榜**，
  全部 C 档（粉丝数只有榜单 10 人有值，均未达门槛）——冷启动路径按设计生效。
- 第 1 名「残叶书言」3 帖跨 3 只股（breadth 百分位 0.83）排在 5 帖但只在 1 只股的
  「做手心灵」之前，正是票面「跨多只股持续出现优先于单股刷屏」的实证。
- **抽查发现新噪声**：「投资如人生」3 帖是同一标题在 002594.SZ 连发（07:40 / 07:42 / 08:13），
  「残叶书言」同一标题发在两只股。当前护栏只按帖子数、不做内容去重，
  票 72 做观点抽取/因子前应补「同作者短时同标题去重」，已记入票 72 背景。
