# 71: 社区舆情 API + Web 页面（博主榜 / 个股热帖 / 采集健康度）

**What to build:** 把已落库的数据接进本地 Web 工作台：新增只读 API、新增「社区」页、在个股详情页
加一个「社区讨论」Tab。另加一块**采集健康度**，让「今天没人讨论」和「今天被封了」在界面上可区分。

**Blocked by:** 68（作者维表）、69（博主评分）、70（同花顺数据）

**Status:** done（2026-11-27；Top 50 抽查样本不足，待扩大采集复验）
**Triage:** ready-for-agent

## 背景

平台已有 React 前端与 FastAPI 路由，个股详情页 `StockDetailPage` 与决策仪表盘 `DecisionPage`
都是现成挂载点。本票只做**只读展示**，不提供任何写接口——采集一律走脚本与调度，符合现有分层。

最大的坑是 PIT：个股详情页如果按 `crawled_at` 取数，会把「今天抓到的三天前旧帖」当成新帖展示，
回测视角更是灾难。所有帖子查询在 SQL 层用 `published_at <= until` 过滤，与票 62 的 `load_news` 一致。

## 改动点

### 1. `quant/api/routers/social.py`（只读）

```
GET /api/social/authors?platform=&limit=&min_score=
GET /api/social/authors/{platform}/{author_id}
GET /api/social/stock/{symbol}/posts?since=&until=
GET /api/social/stock/{symbol}/heat
GET /api/social/runs?date=
```

- 请求/响应模型放 `quant/api/schemas.py`，查询走 `repository.py` 的既有风格。
- `posts` 与 `heat` 都按 `published_at <= until` 做 PIT 过滤。
- `runs` 聚合 `social_fetch_attempt`：按 `status` 分组计数，暴露 `blocked` 数量与最近失败原因。
- 全部端点在社区数据缺失时返回空集合而非 500（采集是旁路，不能拖挂前端）。

### 2. `web/src/pages/SocialPage.jsx`

三块：

- **博主榜**：平台切换、分数/粉丝数/命中广度排序、`tier` 标签（A/B/C）、点击展开近期帖。
- **个股热帖流**：按 symbol 查，展示标题、作者、时间、阅读/回复数、来源链接。
- **采集健康度**：当日 ok/empty/failed/skipped 计数 + 熔断提示；`blocked > 0` 时显式告警。

`web/src/api.js` 加对应请求函数，`App.jsx` 加路由与导航项，标签中文沿用 `pipelineLabels.js` 风格。

### 3. 个股详情页嵌入

`StockDetailPage.jsx` 增「社区讨论」Tab，复用现有页面布局，展示该股近 N 日热帖与
「是否被 Top 博主提及」标记。

### 4. 缺口状态

若 `social_crawl_enabled=false` 或当日无 attempt 记录，页面显示「尚未采集」而非「无讨论」——
与票 62 的三态门禁语义保持一致。

## 非目标

- 不提供写接口、不做页面触发采集。
- 不做情绪打分、观点抽取（票 72）。
- 不做跨站聚合视图（两平台分开展示，避免粉丝数口径混用）。
- 不做移动端适配。

## 验收

- [ ] 构造一条 `published_at` 为明天、`crawled_at` 为今天的帖子，个股接口在 `until=今天` 时不返回它。
- [ ] 博主榜 Top 50 人工抽查，≥ 80% 是真实活跃作者（票 69 验收的延续检查）。
- [ ] 当日 `skipped` 占多数时，健康度区域显示「疑似风控熔断」，不显示「市场无讨论」。
- [ ] 关闭社区采集开关后，所有端点返回空集合，前端不报错、其余页面不受影响。
- [ ] 每个帖子都带可点击的原始来源 URL。
- [ ] 前端测试沿用 `*.test.jsx` 风格，覆盖空数据、PIT 边界与熔断提示三种状态。

## 实现（2026-11-27）

- `quant/api/routers/social.py` 5 个只读端点（authors / author detail / stock posts /
  stock heat / runs），请求响应模型在 `quant/api/schemas.py`；`posts`/`heat` 在 **SQL 层**
  按 `published_at <= until` 做 PIT；`runs` 聚合 `social_fetch_attempt`，`blocked > 0`
  判 degraded；开关关闭或空库一律返回空集合而非 500。
- `web/src/pages/SocialPage.jsx` 三块：博主榜（平台切换 / 排序 / tier 标签）、
  个股热帖流（标题即原始来源链接）、采集健康度（ok/empty/failed/skipped + 熔断提示）；
  `App.jsx` 增 `/social` 路由与「社区舆情」导航，`api.js` 增 5 个请求函数。
- `StockDetailPage.jsx` 增「社区讨论」卡片，展示该股近 10 条热帖。
- 缺口三态：`social_crawl_enabled=false` 或当日无 attempt → 显示「尚未采集」，
  不显示「市场无讨论」。

### 验证

- `tests/test_ticket71_social_api.py` 9 passed（PIT 边界、榜单排序过滤、作者详情、
  404、heat 聚合、blocked→degraded、无 attempt、开关关闭、空库）；
  `web/src/pages/SocialPage.test.jsx` 4 项覆盖未采集 / 熔断 / empty / 未知状态。
  前端全量 166 passed。
- 已核实票面其余验收：PIT 过滤（构造 `published_at` 为明天、`crawled_at` 为今天的帖子）、
  熔断文案、开关关闭后全部端点返回空集合、每个帖子带可点击来源 URL
  （`SocialPage.jsx:148` 的 `<a href={row.url}>`）。
- **真实数据端到端（15:12）**：小规模真实采集落库后，用 TestClient 进程内
  （override 开关为 true）打 5 个端点全部 200：`authors` 10 条、作者详情返回
  `残叶书言 / score 0.6167 / rank 1 / tier C / 3 帖`、`stock/000001.SZ/posts` 3 条、
  `heat` 12 条、`runs` 为 ok 6 / empty 74 / failed 0 / blocked 0 / status ok
  （empty 来自 74 次主页探测拿不到粉丝数，符合票 68 结论）。
- **「Top 50 人工抽查」结论**：本次仅 3 位作者入榜，凑不够 50 人，故对**全部 3 位**
  逐条核对帖子，3/3 是真实活跃账号（≥3 帖、有实质讨论内容），100% ≥ 80%；
  但样本量不足以代表 Top 50，仍需扩大采集后复验。其中 2 位有同标题连发 / 跨股重发的
  刷屏特征（见票 69 验证记录），不把这项写成「完全通过」。
