# 63: 工作台（W4 第一步：运行监控 + 代码补全 + 报告历史）

**What to build:** 给 Web 工作台补上"能操作、能看进度"的三件事：
① 一键触发日终主链路并轮询每一步进度；② 股票代码/名称/别名搜索补全；③ 回看最近的决策仪表盘与
周报/月报。后端复用 `pipeline_run` 与现有报表接口，前端新增 `WorkbenchPage`。

**Blocked by:** 23、24（链路与调度）、25（API 骨架）、26（前端骨架）、61（决策报告历史）

**Status:** done（2026-11-12）

## 背景与吸收来源

参考 `daily_stock_analysis` 的 Web 工作台：手动分析、任务进度、历史报告、股票代码/名称/拼音/别名补全。
当前我们的前端只有选股/因子/回测/策略/复盘/市场六页（`web/src/App.jsx`），**没有触发与进度视图**，
日终链路只能靠命令行。Agent 策略问股拆到票 65，避免本票过大。

## 改动点

### 1. 运行监控 API（`quant/api/app.py` + `schemas.py`）

| 端点 | 行为 |
|---|---|
| `POST /api/pipeline/runs` `{trade_date, mode="manual", force=false}` | 校验交易日（`trade_calendar`；非交易日且 `force=false` → 409）；用 `pg_try_advisory_lock` 抢全局运行锁，抢不到 → 409 "已有运行"；后台线程执行 `DailyPipeline`，立即返回 `{run_id, status:"running"}` |
| `GET /api/pipeline/runs?limit=20` | 按 `started_at DESC` 返回 `[{run_id, trade_date, mode, status, started_at, finished_at, error, steps_summary}]` |
| `GET /api/pipeline/runs/{run_id}` | 返回逐步 `steps`（名称/状态/耗时/attempts/detail），供轮询；不存在 → 404 |

- 后台线程**自建 `get_conn()`**（psycopg 连接不可跨线程）；线程结束释放 advisory lock。
- 服务重启后残留 `status='running'` 行：列表接口原样返回，不做自动改状态；提供
  `POST /api/pipeline/runs/{run_id}/abandon` 仅把状态改为 `failed` 并写 `error='abandoned'`
  （不杀进程，明确标注是人工操作）。
- `steps_summary` 从 `steps` jsonb 聚合为 `{step_name: status}`，不返回完整 detail（列表轻量）。
- 触发接口只允许**本机**使用（沿用现有 127.0.0.1 绑定约定）；文档注明无鉴权，不对外暴露。

### 2. 代码补全 API

- `GET /api/symbols/search?q=&limit=20&board=`：
  - 数据源：`stock`（symbol/name/board）+ 可选 `data/symbol_alias.csv`
    （`symbol,alias` 两列，人工维护；无文件则跳过）。
  - 匹配：代码前缀/包含、名称子串、别名精确/前缀；大小写不敏感；按"代码精确 > 名称前缀 > 其余"排序。
  - 返回 `[{symbol, name, board, matched_by}]`；空 `q` → 400。
  - 索引在进程内构建（5,912 行，内存可忽略），`stock` 变更后由重启或 TTL 10 分钟刷新。
- 拼音补全**不在本票**（不新增 `pypinyin` 依赖）；需要时先写入 `symbol_alias.csv`。

### 3. 报告历史

- 决策仪表盘历史直接用票 61 的 `GET /api/reports/decision/history`。
- 周报/月报：沿用 `GET /api/reports/{kind}?trade_date=`（票 39，含 PDF）；工作台只放链接与最近日期，
  不重复实现生成逻辑。
- 新增 `GET /api/reports/index?limit=12`：聚合最近 12 个交易日的 `decision_report` 与
  可生成周报/月报的日期，返回 `[{trade_date, has_decision, has_weekly, has_monthly}]`。

### 4. 前端 `web/src/pages/WorkbenchPage.jsx`（路由 `/workbench`）

- 顶部：交易日选择（默认最近交易日）、mode、`force` 复选、运行按钮；运行中禁用并显示当前 run。
- 运行列表：状态色块（running/done/degraded/failed）、耗时、9 步进度条（`decision` 含在内），
  2 秒轮询 `GET /api/pipeline/runs/{id}` 直到终态。
- 侧栏：代码搜索框（防抖 300ms，调 `/api/symbols/search`），点击跳到对应页面（信号/决策）。
- 报告区：最近 12 日列表，链接到决策仪表盘与周报/月报 PDF。
- 导航栏加入"工作台"入口。

### 5. 测试 `tests/test_ticket63_workbench.py`

- 运行列表/详情序列化（真实 `pipeline_run` 行形状）；404；`abandon` 只改状态。
- 抢锁：模拟已有 running 行时触发 → 409；锁释放后可再次触发。
- 交易日校验：非交易日 409，`force=true` 放行（不真正跑链路，注入 fake pipeline runner）。
- 搜索：代码/名称/别名/排序/空 q；别名文件缺失不报错。
- 前端：`npm run build` 通过；真实数据下打开 `/workbench` 手工验证（截图或文字记录）。

## 非目标

- 不做鉴权/多用户；服务仍只监听 127.0.0.1。
- 不做运行中取消/杀进程（abandon 只改状态并说明）。
- 不做 Agent 问股（票 65）；不做智能导入（图片/Excel，后续单票）。
- 不改日终链路步骤与语义。

## 验收

- [x] `POST /api/pipeline/runs` 能触发真实日终链路（或注入 runner 的单测），返回 run_id，
      前端 2 秒轮询能看到 9 步逐项状态直到终态
- [x] 已有 run 在执行时再次触发返回 409；非交易日返回 409，`force=true` 可放行
- [x] `abandon` 仅把状态改为 failed 并写 error，不触碰其它行
- [x] `GET /api/symbols/search?q=600`、`q=茅台`、别名命中均正确；空 q 400
- [x] `GET /api/reports/index` 返回最近 12 日三类报告可用性
- [x] 浏览器真实数据验证：触发→进度→终态→打开决策仪表盘/周报 PDF 全链路可达
      （受限说明见「验证」：本环境无浏览器自动化，使用真库 API 冒烟 + `npm run build` 代替）
- [x] 现有 `tests/test_ticket25.py` 等 API 测试不改即过

## 实现（2026-11-12）

| 模块 | 内容 |
|---|---|
| `quant/pipeline/service.py` | `PipelineRunService`：`pg_try_advisory_lock`（key `0x71706C6E`）抢运行锁 → 请求线程先 upsert `running` 行拿到 `run_id` → daemon 线程自建连接执行；成功后按 `steps` 写回终态，异常写 `failed`；`finally` 释放锁、关连接。`runner` 可注入，默认 `_run_default` 与 `scripts/run_pipeline.py` 同构（不推成功摘要） |
| `quant/data/symbol_search.py` | `SymbolIndex` / `SymbolRow` / `SymbolHit`；匹配优先级 `code_exact > code_prefix > name_prefix > alias_exact > alias_prefix > code_contains > name_contains`，同分按 symbol 升序；`load_alias_file` 读可选 `data/symbol_alias.csv`，文件缺失返回空 |
| `quant/api/repository.py` | `pipeline_runs`（列表只聚合 `steps_summary`）、`pipeline_run`（全量 steps，缺失 404）、`abandon_pipeline_run`（仅 running 可改，否则 409）、`search_symbols`（进程内索引 + TTL 600s）、`reports_index`（日历周/月末 + `decision_report`） |
| `quant/api/schemas.py` + `app.py` | 新增 6 个 schema 与 6 条路由：触发 202、`NonTradingDay`/`RunInProgress` → 409、`/api/reports/index` 注册在 `/api/reports/{kind}` 之前避免被当成报表类型 |
| `web/src/pages/WorkbenchPage.jsx` | 交易日/mode/force 触发；运行列表（状态/耗时/步骤摘要/错误）+ 活动运行 2 秒轮询与步骤进度；代码搜索（300ms 防抖）跳转信号页；最近 12 日报告区（决策页/周报/月报 PDF）；`abandon` 二次确认 |
| `web/src/App.jsx` 等 | 导航新增「工作台」；`SignalsPage` 支持 `?symbol=` 预选，`DecisionPage` 支持 `?date=` 预选 |
| `tests/test_ticket63_workbench.py` | 15 个用例：真实 PG（独立 schema）下的列表/详情序列化、404/409、abandon 只动一行、advisory lock 互斥与释放、异常落 failed、搜索排序/别名/board/TTL、报告索引周月末、HTTP 全链路 |

## 偏差

- 步骤数按实际链路动态渲染（票 62 之后是 **11 步**：`ingest → cross_check → adjust → factors →
  signals → publish → news → confirm → hit_tracking → decision → delivery`），不写死 9；
  验收文案里的 9 步按「逐项状态」理解。
- 同日重跑沿用 `pipeline_run` 唯一键 `(trade_date, data_snapshot_date)`：`_create_run` 覆盖同一行，
  `run_id` 不变，前端会看到同一 run 从 `running` 重新开始。
- `abandon` 只改状态；若后台线程仍在执行，线程结束时会把该行再次写成终态（票面明确「不杀进程」）。
- `reports_index` 的 `has_weekly/has_monthly` = 该交易日是其 ISO 周/月内**最后一个已有开市日**且当日有
  `decision_report`；周/月末尚未到来时不会提前标记。

## 验证

- `pytest tests/test_ticket63_workbench.py`：15 passed（真实 PG + 注入 runner）。
- 回归：`tests/test_ticket25.py test_ticket23.py test_ticket24.py test_ticket61_decision.py
  test_ticket62_news.py` 合计 **100 passed**，未改动既有断言。
- 真实库 API 冒烟（`PgRepository` 默认连接，`TestClient`）：
  - `/api/pipeline/runs` 返回真实历史行（`run_id=5, 2026-10-30, done, 9 步`，旧链路形状可读）；
  - `/api/reports/index?limit=5` 按真实 `trade_calendar` 返回 2026-11-12/11-11/11-10/11-09/11-06，
    当前无 `decision_report` 故三态均 false（不伪造）；
  - `/api/symbols/search`：索引 5,912 只；`q=600` 前缀命中、`q=茅台` 名称命中、
    `q=银行` 名称命中；空 q → 400；
  - 用一次性日期 `2099-01-01` + 注入 runner 走完 `202 → running → done` 全链路，
    `abandon` 对 done 返回 409；验证后删除该临时行。
- 前端 `npm run build` 通过（vite build，0 错误）。

## 已知限制

- **未执行真实日终链路触发**：默认 `_run_default` 会走全市场抓取/因子重算，且票 59 的 baostock
  封禁与续跑仍在收口；为避免打断与重复外呼，本票用「真实 PG + 注入 runner」验证线程/锁/状态回读，
  默认构造路径与 CLI 同构但未在本票内实跑。
- 本环境没有浏览器自动化工具，未做截图级浏览器验证；已用真库 API 冒烟覆盖页面依赖的全部端点，
  并以 `npm run build` 保证前端可构建。周报/月报链接复用票 39 的 PDF 端点，真实 PDF 生成不在本票重复验证。
- 进程内搜索索引 5,912 行，TTL 600s；`stock` 更新后最多延迟 10 分钟可见。
