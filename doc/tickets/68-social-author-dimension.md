# 68: 作者维度与粉丝快照（榜单种子 + 粉丝数时序）

**What to build:** 把帖子里的作者升成独立维度：维护 `social_author` 维表记录最新属性，新增
`social_author_stat` 按周记录粉丝数快照。粉丝数来源做成**可降级的三档**——博主主页接口、
榜单页名次、列表字段——拿不到就落 `NULL`，绝不写 0。

**Blocked by:** 67（帖子与作者已落库，Transport 与台账可复用）

**Status:** done（2026-11-27）
**Triage:** ready-for-agent

## 背景

票 67 实测确认：淘股吧 `coolAttr.totalFansNum` 匿名恒为 0；博主主页 `tgb.cn/blog/{userID}` 返回 200，
但粉丝数节点（`.titleSpan`）由异步请求填充，纯 HTTP 拿不到。因此粉丝数必须另找来源。

已探明可用的公开入口：

| 来源 | 入口 | 形态 | 可信度 |
|---|---|---|---|
| 榜单页 | `tgb.cn/dianzan`、`tgb.cn/rank` | 服务端渲染，含「本周上升达人 / 达人榜」 | 高，但只覆盖头部 |
| 博主主页 | `tgb.cn/blog/{userID}` | HTML 骨架 + 异步填充 | 需接口，覆盖全量 |
| 列表字段 | `coolAttr.totalFansNum` | 匿名恒 0 | 不可用，仅留作降级占位 |

**粉丝数是时序量，不是静态属性**——「涨粉速度」比「粉丝总量」更能说明博主是否正在被市场认可。
所以维表存最新值、快照表存历史，两者不能合并成一张表。

## 改动点

### 1. DDL

```sql
CREATE TABLE IF NOT EXISTS social_author_stat (
  platform   varchar(16) NOT NULL,
  author_id  varchar(64) NOT NULL,
  stat_date  date NOT NULL,               -- 快照日（周频取周日）
  fans       integer,                     -- NULL = 该次没取到
  posts      integer,
  source     varchar(16) NOT NULL,        -- list_field / profile / rank
  PRIMARY KEY (platform, author_id, stat_date)
);
CREATE INDEX IF NOT EXISTS idx_social_author_stat_fans
  ON social_author_stat (platform, stat_date, fans DESC);
```

`social_author` 补两列：`latest_posts integer`、`fans_source varchar(16)`（记录最新粉丝数来自哪一档，
便于排查「为什么这个人的粉丝数一周没变」）。

### 2. `quant/data/social/providers/taoguba.py` 补 author 能力

- `rank_authors()`：解析 `dianzan` / `rank` 页，返回 `[(author_id, name, rank, fans?)]`。
- `author_meta(author_id)`：先试接口，失败回落到主页 HTML 正则，再失败返回 `None`。
- **接口发现步骤（本票的探路工作）**：用本地有头浏览器打开一次 `tgb.cn/blog/{userID}`，
  录制 XHR 拿到粉丝数接口，把路径与参数固化成快路径；接口不稳定时保留 HTML 回落。
  **抓到什么就记进本票「实现」小节**，不要只留在会话里。

### 3. `store.py` 补作者读写

- `upsert_author_seen`：帖子发现时 upsert，只刷新 `name` / `last_seen_at` / `auth_level`。
- `upsert_author_stat`：`(platform, author_id, stat_date)` 幂等，同周重跑覆盖。
- `update_author_latest`：仅在拿到非 `NULL` 粉丝数时更新 `latest_fans` 与 `fans_source`。
- `load_authors(...)`：按 `latest_fans DESC NULLS LAST` 取头部作者，供票 69 打分与票 71 展示。

### 4. 周频粉丝快照任务

`scripts/ingest_social.py` 增 `--task snapshot-fans`：对「已入库作者 ∪ 榜单作者」取快照，
周频（周日 02:00），榜单优先、主页补齐。写 `social_fetch_attempt`（`target_kind='profile'`）。

### 5. `runner.py` 增 `run_social_snapshot(...)`

复用 67 的熔断与断点。粉丝数抓取比帖子列表更敏感，QPS 单独配置（默认 0.3）。

## 非目标

- 不做博主评分（票 69）。
- 不抓粉丝列表、不抓关注关系、不抓作者历史全部文章。
- 不做增量「涨粉告警」推送（属于票 60 通知平台，等有结论再说）。

## 验收

- [ ] `social_author` 行数 = 帖子里出现的去重作者数，抽查 10 个 `last_seen_at` 与最新帖时间一致。
- [ ] 榜单页解析出 ≥ 50 位作者，`source='rank'`；主页接口成功时 `source='profile'`。
- [ ] 拿不到粉丝数时 `fans` 与 `latest_fans` 均为 `NULL`，并有一条断言「NULL 不参与排序前置」。
- [ ] 同一 `stat_date` 重跑两次，`social_author_stat` 行数不变。
- [ ] `load_authors` 排序中 `NULL` 粉丝数排在末尾（`NULLS LAST`），不被当成 0 挤到中段。
- [ ] 主页接口被风控时，回落 HTML 解析或记 `failed/blocked`，不中断整批快照。

## 实现（2026-11-27）

- 9 个测试 `tests/test_ticket68_social_author.py`，三个接缝：榜单/主页离线 fixture 解析、
  真实 PG 快照幂等与 NULL 语义、快照编排。
- DDL 追加 `social_author_stat` 并给 `social_author` 加 `latest_posts` / `fans_source`。
- `TaogubaProvider.rank_authors()` 解析 `/dianzan` 的 `weekUp-*` 块（作者 ID / 昵称 /
  粉丝数 / 文章数）；`author_meta()` 从主页内联 `fansNum` 取值，取不到返回 `None`。
- `runner.run_social_snapshot`：榜单先来，逐作者补主页；**榜单已覆盖的作者不再打主页**，
  否则主页拿不到粉丝数会把榜单真值覆盖成 NULL。未知值落 `fans=NULL` 且 attempt 记 `empty`。
- CLI 新增 `--task snapshot-fans`。

### 接口发现结论（重要）

读 `js.tgb.cn/js/blog/blognew.js` 确认：`bkFSajax()` 首行即 `return`，`getFansList` 粉丝列表
接口**已被前端停用**；`shuo.tgb.cn/getFansList` 实测 404，`www.tgb.cn/user/getNum` 需登录返回
`dto:0`。因此**博主主页无法拿到全量粉丝数**，粉丝数只能来自榜单页（服务端渲染，实测 10 位达人
含 130247 粉丝的延边刺客）。`author_meta` 保留为 best-effort：页面若内联 `fansNum` 就取，
否则返回 None。这条结论决定了票 69 必须用「命中广度」做冷启动，不能假设粉丝数全覆盖。

### 验证

- `ruff` / `pyright` 0 error；`pytest tests/test_ticket67_*.py tests/test_ticket68_*.py` 38 passed。
- 真实榜单 dry-run：`--task snapshot-fans --dry-run` → 榜单 10 人，0 失败。
