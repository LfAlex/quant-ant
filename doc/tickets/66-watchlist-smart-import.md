# 66: 自选股与智能导入（W5：自选清单 + 批量补全 + 聚合卡片）

**What to build:** 补齐 `daily_stock_analysis` 最后一块未吸收的能力——自选股：
① 用户维护一份自选清单（PG 持久化，增删幂等，可带备注）；
② 批量导入：粘贴文本/CSV，支持 `600000`、`600000.SH`、`SH600000`、名称/别名，
   逐条归类为 `added / existing / unknown / ambiguous`，不猜测、不静默丢弃；
③ 聚合卡片：每只自选股一行，带最新价与涨跌幅（PIT，日线 parquet）、
   最新策略信号（日期/策略/排名/分数）、决策结论与关键价位、近 7 日新闻计数与最新标题、
   最新 LLM 分析结论；任一数据源缺失只置空，不阻断整页。
前端新增 `/watchlist` 页面（搜索补全添加 + 导入弹窗 + 卡片表 + 删除 + 空态）。

**Blocked by:** 25（API）、26（前端）、61（决策报告）、62（新闻）、63（代码补全）、64（LLM 分析）

**Status:** done（2026-11-12）

## 背景与吸收来源

`daily_stock_analysis` 的 Web 端有自选股与"智能导入补全"：用户把感兴趣的代码/名称丢进来，
系统补全成标准代码并在一屏内汇总行情、分析结论与新闻。票 63 已交付代码/名称/别名搜索
（`GET /api/symbols/search`），并把"智能导入"显式留到后续单票（票 63「非目标」）。
本票只做**文本/CSV 导入**，不做图片 OCR 与 Excel 二进制解析（见非目标）。

现状（2026-11-12）：

| 位置 | 现状 |
|---|---|
| `stock` | 5,912 只，含 `symbol/name/board`；`data/symbol_alias.csv` 可选 |
| `quant/data/symbol_search.py` | 进程内索引，支持代码/名称/别名匹配 |
| `decision_report` | 每交易日一份，`payload.cards[]` 含 `conclusion/levels/close` |
| `news_item` / `llm_analysis` | 按 symbol + 时间可查 |
| 前端 | 无自选股页面；无任何"用户偏好"持久化 |

## 改动点

### 1. DDL（`scripts/bootstrap_db.sql`）

```sql
CREATE TABLE IF NOT EXISTS watchlist_item (
  symbol      varchar(16) PRIMARY KEY REFERENCES stock(symbol),
  note        varchar(200),
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
```

### 2. 新包 `quant/watchlist/`

| 模块 | 内容 |
|---|---|
| `importer.py` | `tokenize_import(text)`：按换行/逗号/分号/制表符/空白切分，跳过 `#` 注释、空串与表头（`代码/名称/symbol/name`）；`load_symbol_table(conn)`：一次读 `stock` + 别名文件；`resolve_import(text, table)`：代码/带后缀/交易所前缀/名称精确/别名精确，产出 `symbols / matched / unknown / ambiguous` |
| `store.py` | `list_items`、`add_item(symbol, note)`、`add_many(symbols)`、`remove_item(symbol)`；UPSERT 幂等，返回 `created/existing`；删除不存在的行返回 false |
| `service.py` | `build_watchlist(conn, data_dir, trade_date=None)`：参考日默认 `trade_calendar` 最近开市日（≤今天）；逐票聚合行情/信号/决策/新闻/LLM；全部来源缺失时字段为 null |
| `__init__.py` | 导出 store/service/importer 公共函数 |

聚合口径：

- **行情**：`data/daily/**/symbol=X.parquet` 中 `date <= 参考日` 的最后两根收盘价；
  `pct_change = close / prev_close - 1`；不足两根时 `pct_change=null`。
- **信号**：该票 `strategy_signal` 最新 `trade_date` 的一行（同日多策略取分数最高），
  排名用同日同策略 `score` 降序计数，返回 `{trade_date, strategy_id, strategy_name, rank, score, weight}`。
- **决策**：最新一份 `decision_report` 的卡片（按 symbol 匹配），返回
  `{trade_date, conclusion, trend, close, levels}`；无卡片为 null。
- **新闻**：`published_at` 落在 `[参考日 00:00 - 7d, 参考日 23:59:59]`（Asia/Shanghai），
  只在 `symbol` 精确匹配上计数（市场级新闻不计入），返回 `{count_7d, latest_title, latest_at}`。
- **LLM**：该票 `llm_analysis` 最新一行，仅 `status='ok'` 时给 `conclusion`，否则给 `status`。

### 3. API（`quant/api/app.py` + `schemas.py`）

| 端点 | 行为 |
|---|---|
| `GET /api/watchlist?trade_date=` | 返回 `{as_of, items[], missing[]}`；`trade_date` 缺省取最近开市日 |
| `POST /api/watchlist` `{symbol, note?}` | 解析并添加；未知/歧义 → 404；返回 `{symbol, name, note, created}` |
| `DELETE /api/watchlist/{symbol}` | 删除；不存在 → 404 |
| `POST /api/watchlist/import` `{text}` | 解析并批量添加；返回 `{added[], existing[], unknown[], ambiguous[]}`；空文本 → 422（Pydantic `min_length=1`） |

- 符号统一经 `resolve_import` 校验，不接受"猜一个最像的"。
- 路由不触网；参考日行情只读本地 parquet。

### 4. 前端 `web/src/pages/WatchlistPage.jsx`（路由 `/watchlist`）

- 顶部：`AutoComplete`（调 `/api/symbols/search`，300ms 防抖）+ 备注输入 + 添加；
  "批量导入"按钮打开 `Modal`（`Input.TextArea`），提交后展示四类计数与明细。
- 表格列：代码/名称、最新价、涨跌幅（红涨绿跌）、策略信号（策略名 + 排名/分数 + 日期）、
  决策结论（关注/观望/回避 tag）与关键价位、近 7 日新闻（计数 + 最新标题 tooltip）、
  LLM 结论（关注/观望/回避或状态）、备注、删除。
- `as_of` 与"数据缺失"提示；空清单展示导入引导。
- 导航加入"自选股"入口（`StarOutlined`）。

### 5. 测试 `tests/test_ticket66_watchlist.py`

- 真实 PG 独立 schema `ticket66_test`（`CREATE TABLE ... LIKE public.x INCLUDING ALL`）+ 真 parquet。
- 导入：代码三种写法、名称、别名、重复、表头/注释、未知、同名歧义。
- 存储：添加幂等、备注更新、删除不存在返回 false。
- 聚合：行情/涨跌幅、信号排名、决策卡片、新闻窗口与计数、LLM 结论；缺源字段为 null。
- API：增删查、导入四分类、空文本 422、未知符号 404。
- PIT：参考日之后的行情、信号、决策、新闻、LLM 均不进入卡片。
- 断网：monkeypatch `socket.getaddrinfo`（只放行 localhost）后调用聚合服务仍成功。

## 非目标

- 不做图片 OCR、Excel 二进制、PDF 导入（只接受文本/CSV 粘贴；后续单票）。
- 不做多用户/鉴权/分组标签；自选清单是单实例偏好表。
- 不做实时行情与盘中刷新；行情以日线 parquet 为准。
- 不改策略信号、决策、新闻、LLM 的生成逻辑，只读聚合。
- 不把自选股接入日终链路（它是展示层，不产生信号）。

## 验收

- [x] 添加/重复添加/删除幂等；未知符号 404；备注可更新并回读
- [x] 导入支持 `600000`、`600000.SH`、`SH600000`、名称/别名；四类结果正确，重复折叠
- [x] 卡片含最新价/涨跌幅、信号（日期/策略/排名/分数）、决策结论与价位、近 7 日新闻、LLM 结论
- [x] 任一来源缺失时字段为 null 且其余卡片正常返回
- [x] `/watchlist` 可用：补全添加、导入、删除、空态；`npm run build` 通过
- [x] 真 PG + 真 parquet 测试通过；聚合路径零外部调用

## 实现

| 文件 | 内容 |
|---|---|
| `scripts/bootstrap_db.sql` | 新增 `watchlist_item`（PK + FK `stock(symbol)`，`note/created_at/updated_at`） |
| `quant/watchlist/importer.py` | `tokenize_import`、`load_symbol_table`、`resolve_import`、`resolve_symbol`；CSV 多列逐个解析，解析不了的进 `unknown`，不静默丢弃 |
| `quant/watchlist/store.py` | `add_item`（`ON CONFLICT` + `xmax=0` 判 created；`note=None` 保留旧值、`""` 清空）、`add_many`（保序去重、不覆盖备注）、`remove_item`、`list_items/get_item`（JOIN `stock` 取名称/板块） |
| `quant/watchlist/service.py` | `build_watchlist`：参考日默认最近开市日；行情取本地 parquet `date<=as_of` 最后两根；信号 `DISTINCT ON` 取最新日并按同日同策略分数计算 rank；决策取最近一份报告卡片；新闻按 Asia/Shanghai 7 日窗口计数；LLM 仅 `status='ok'` 返回结论；任一来源缺失只置空并汇总到 `missing` |
| `quant/api/repository.py` | Protocol + `PgRepository` 四个方法；POST/DELETE 先解析 token，歧义/未知抛 `NotFound`（带候选） |
| `quant/api/schemas.py` / `app.py` | `Watchlist*` 模型 + `GET/POST/DELETE /api/watchlist`、`POST /api/watchlist/import` |
| `web/src/pages/WatchlistPage.jsx` | 补全添加 + 导入 Modal（四分类结果）+ 聚合表格（价/幅/信号/决策价位/新闻/LLM/备注/删除）+ 缺源提示 + 空态 |
| `web/src/App.jsx` | 导航「自选股」（`StarOutlined`）与 `/watchlist` 路由 |
| `tests/test_ticket66_watchlist.py` | 15 个用例：解析（离线）、存储、聚合、PIT、缺源、API、零外部调用 |

## 偏差与取舍

- **空文本返回 422 而非 400**：请求体校验交给 Pydantic（`min_length=1`），与现有端点一致；错误信息仍是标准校验明细。
- **导入不做"模糊匹配"**：名称/别名只做精确（小写）匹配；裸代码只在 `stock` 中唯一时命中。同名多票进 `ambiguous` 并返回候选，避免猜错标的。
- **CSV 额外列不丢弃**：名称、行业、备注等列会被当作 token 继续解析；能命中的并入结果，命不中的进 `unknown`，由前端原样展示。
- **信号同日多策略取最高分**：与选股榜口径一致；rank 在读取时按同日同策略计数，不新增存储列。
- **`missing` 是全局提示**：用于告诉用户"这一类数据整批不可用"（如当前开发库无新闻/LLM），单票缺源仍只把该票字段置空。
- **服务层 `trade_date` 必须是 `date`**：API 查询参数由 FastAPI 转换；直接调用 `build_watchlist` 的脚本需传 `date`，不做字符串隐式转换。
- **决策价位原样透传**：真实 `decision_report` 的 `levels` 除 `entry/stop/target` 外还有字符串 `basis`，响应模型因此用 `dict[str, Any]`；若收窄为 `float` 会让真实数据触发 500（已补回归用例）。
- **导入兼容 Excel CSV 的 UTF-8 BOM**：首个 token 的 BOM 会在清洗时剥离，避免 `\ufeff600000` 被误判为未知项。

## 验证

- `tests/test_ticket66_watchlist.py`：`18 passed`（真 PG 独立 schema + 真 parquet；含参考日之后的行情/信号/决策/新闻/LLM 全部不可见；含真实 `levels.basis` 与 CSV BOM 回归）。
- 定向回归：`test_ticket25/26/38/61/62/63/64/65` 共 `120 passed`；全量 `1192 passed`。
- 前端：`npm run build` 通过（Vite 5）。
- 真实数据冒烟（2026-10-30）：`601688.SH / 301428.SZ / 600289.SH` 三票行情（16.99 / 40.99 / 5.27）、信号（龙头战法 rank 1；M3演示策略 rank 1/2）、决策卡片（关注/观望、趋势、rank）均正确；`missing=['news','llm']` 与开发库现状一致；冒烟后自选表已清空。
- 真实 API 冒烟：带 `levels.basis` 的决策卡片经 `GET /api/watchlist` 返回 200（修复前 500）；冒烟后自选表已清空。

## 已知限制

- 单实例偏好表，无用户/鉴权/分组；多人共用一套自选清单。
- 只支持文本/CSV 粘贴，不支持图片 OCR、Excel 二进制或 PDF 导入。
- 行情按日线 parquet 展示，非实时；盘中不刷新。
- 聚合上限 200 只（`MAX_ITEMS`），无分页；超出部分不展示。
- 新闻只统计 symbol 精确匹配的条目，市场级新闻不计入自选卡片。
- 开发库当前 `news_item`/`llm_analysis` 为空，卡片相应字段为 null 且 `missing` 有提示；补齐需另跑新闻抓取与 LLM 分析。
