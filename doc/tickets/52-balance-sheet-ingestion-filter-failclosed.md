# 52: 资产负债表落库 + 硬过滤对整列缺失失败关闭

**What to build:** 让「因数据缺失而无法判定的硬过滤」不再静默清空榜单。两件事：①`financial_report` 的 `total_assets`/`total_liab` 真实入库（票 27 只落了利润表与 ROE，资产负债表两个字段 0 行非空），使 `debt_ratio` 可算；②`apply_filters` 在某个过滤项的输入列**整列无值**时不再把全部候选判为不合格，而是显式报告「该条件无法判定」并计入 `pipeline_run` 明细与新鲜度告警。

**Blocked by:** 27 真实财务入库；18 过滤器与打分引擎；51 厚度/宽度审计（本票的起因与实测来自票 51）

**Status:** done（2026-11-03，见验收记录）

## 为什么会漏（票 51 实测，2026-11-03）

出厂配置 #15 `价值低估值v1` 在 2026-10-30 当日 0 条榜单。漏斗实测：宇宙 5,569 → 硬过滤后候选 **0**，首次失败原因分布 `{roe: 3836, mktcap: 1024, debt_ratio: 449, limit: 138, industry: 100, st: 22}`。走到 `debt_ratio` 的 449 只**全部被淘汰**，因为：

- `financial_report` 198,635 行：`revenue` 195,093 / `net_profit` 198,464 / `roe` 193,083 非空，**`total_assets` 与 `total_liab` 均 0 行非空**；
- `quant/pipeline/backend.py:771` 用 `liab / assets` 算 `debt_ratio` ⇒ 该列恒为全 NaN；
- `quant/strategy/filters.py:120` 的条件是 `debt.isna() | (debt > max)` ⇒ NaN 一律「排除」。

三段各自都「没错」，合起来是一个谎：把「我们不知道这些股票的资产负债率」执行成了「这些股票都不合格」。而且日志里没有一行说明是哪个过滤器清零的，主链路照跑、publish 记 0 条、新鲜度检查把它当「跑通了但榜单为空」放行（票 51 验收记录里那条「2 个榜单为空」就是这个）。

## 验收条件

- [x] `financial_report.total_assets` / `total_liab` 有真实值：抽样 ≥50 只标的逐季核对源（akshare 资产负债表按报告期 / baostock 对应接口），字段口径写明「资产总计」「负债合计」（非流动负债），并记录来源与抓取日；空返回必须非零退出，禁止静默补 0。**（2026-11-03 达成，见验收记录 1）**
- [x] `debt_ratio` 可算后实测当日非空数（当前 0），并复跑 #15 漏斗：`debt_ratio` 淘汰数从 449 变成「按真实比率判定」，榜单条数 > 0 或给出「过滤后确实无合格标的」的证据。**（2026-11-03 实测：当日非空 0 → 5,217，#15 榜 0 → 30 条，见记录 2）**
- [x] `apply_filters` 对**整列无值**的过滤项失败关闭：不淘汰候选，改为返回/上报 `filter_unavailable:<name>`；`pipeline_run.steps` 与 API 可见；一条策略的所有硬过滤都不可用时，publish 明细必须写明榜单不可信而不是输出空榜。**（代码、单测与 API 用例到位；当日实测 0 个策略触发，见记录 3——即现在的空/窄榜不再是「跳过」造成的。告警链路只有单测证据，未做真实触发验证）**
- [x] 判据只针对「整列无值」：单标的缺值仍按现有语义排除（那是数据覆盖问题，不是判定能力问题），此区分须有测试固定。**（`tests/test_ticket52.py` 记录 4）**
- [x] 新鲜度检查（票 33）新增一项：当日被上报为 `filter_unavailable` 的过滤条件计数 > 0 时告警，列出条件名与受影响策略。**（`filters_unavailable()` + `check_signals`，同上：当日无触发）**
- [x] 测试：整列 NaN ⇒ 不淘汰且上报；部分 NaN ⇒ 仍淘汰；全部有值 ⇒ 行为与本票之前一致（回归）；财务抓取空返回 ⇒ 非零退出。**（32 项，全量 885 通过，见记录 4）**
- [x] 票 51 的「不一致 5/6」在本票关闭后回填结论。**（已回填至票 51）**

## 交付

- `scripts/ingest_balance_sheet.py`（新）：东财 `stock_zcfz_em` 按报告期**一次返回全市场**（约 5,200 行/期），逐季补 `total_assets`/`total_liab`。`--since-year/--until-year/--periods/--limit/--resume/--dry-run`；空表或「有行但无一有效」⇒ 抛错并计入失败清单 ⇒ 退出码 1；进度文件 `data/balance_progress.json` 只在成功期写入。
- `scripts/audit_filter_funnel.py`（新）：只读漏斗体检，逐配置打印「宇宙 → 硬过滤 → 因子约束 → 榜单」的 counts、首次排除分布、`unavailable`、打分项与硬约束的当日宽度/阈值区间（票 53 的阈值可满足性体检直接用同一个入口）。
- `scripts/verify_balance_sheet.py`（新）：入库值异源核对（新浪逐标的资产负债表 vs 东财全市场快照），容差默认 1%；比对数不足、超容差、或未验证笔数超过已验证 ⇒ 非零退出。新浪取不到的标的计入「未验证」并打印原因，不算通过。
- `quant/data/ingestion/base.py`：新增 `BalanceSheet` 模型。`akshare_adapter.py`：`fetch_balance_sheet(report_date)` + `parse_akshare_balance_sheet()`（缺字段 ⇒ `ValueError("…接口变更？")`；无效行只丢弃不补 0，调用方用源行数与返回行数之差核对）。`financial_parse.py`：`parse_cn_date()`（源没给日期返回 None，不猜）、`quarter_end_date()`。
- `quant/data/financial.py`：`store_balance_sheet()` — 已有同期行只 UPDATE `total_assets/total_liab/balance_source/balance_fetched_at`，**不覆写利润表的 `source` 与 `announce_date`**；无同期行且标的在 `stock` 表内才新建，公告日取源侧真实公告日、源没给才退回法定截止日；标的不在 `stock` ⇒ 计入 `skipped`。
- `scripts/bootstrap_db.sql` + 线上：`financial_report.balance_source varchar(24)` / `balance_fetched_at timestamptz`（资产负债表的来源与抓取时间单独记，与利润表分族）。
- `quant/strategy/filters.py`：`FilterResult.unavailable` + `judgable()` — 过滤项所需 meta 列**整列无值**时跳过该项并上报；列根本不存在仍然 `ValueError`（那是接口契约破了，不是缺数据）。
- `quant/strategy/engine.py`：`filter_universe()` 先取一次当日因子截面再判定，因子阈值硬约束同样区分「整列无值 ⇒ `factor:<name>` 不可判定」与「单标的缺值 ⇒ 排除」；新增 `last_filter` 属性暴露当日判定明细。
- `quant/pipeline/backend.py`：signals 步骤 detail 增 `filter_unavailable`，publish 步骤增 `unreliable` + `unreliable_reason`（榜单可能含本应被排除的标的）；`PipelineContext.filter_unavailable`（`quant/pipeline/daily.py`）跨步骤传递。
- `quant/pipeline/freshness.py`：`pipeline_steps()` / `filters_unavailable()`；`check_signals` 在不可判定计数 >0 时 `ok=False` 并把「N 个策略的硬过滤因输入整列无值被跳过：策略[条件]」写进 detail（告警只发失败项，所以必须是不 ok）。
- `quant/api/repository.py` + `schemas.py`：`GET /strategies/{id}/signals` 返回 `filter_unavailable`，注释写明「非空即榜单宽于配置，不可直接采信」。
- `tests/test_ticket52.py`（新，32 项）。

## 验收记录（2026-11-03）

### 记录 1：资产负债表真实落库

`.venv/bin/python -m scripts.ingest_balance_sheet --since-year 2016` ⇒ **43/43 个报告期（2016Q1→2026Q3）全部成功，退出码 0**：更新 186,092 / 新建 9,085 / 标的不在 `stock` 表 63 / 源侧无效行 177。产物 `logs/balance_backfill.log`、`data/balance_progress.json`。

- `financial_report` 现在 207,720 行，其中 `total_assets` 与 `total_liab` 非空 **201,890 行 / 195,177 个 (symbol, report_period) 对**（票 51 实测为 **0**）。差值 6,713 行是同一报告期的多版本行（票 27 双源留下的 `baostock` + `akshare_est` 并存），同组内资产值实测一致（`count(distinct total_assets) > 1` 的组数 = 0）。
- 来源与时间全部标注：`balance_source` 非空 201,890（本期只有 `akshare_zcfz_em` 一个来源）、`balance_fetched_at` 非空 201,890。
- 口径：`资产-总资产` = **资产总计**、`负债-总负债` = **负债合计**（不是流动负债），单位元；`负债合计 > 资产总计`（真资不抵债）217 只 / 817 对，都是 ST 类标的，不是字段错位——见下面异源核对。
- 空返回非零退出：`tests/test_ticket52.py::test_main_exits_nonzero_when_source_empty`（stub 源返回空表 ⇒ `main()==1` 且不写进度文件）；`test_ingest_period_raises_on_empty_source` / `..._when_no_valid_rows`。

异源核对（新浪 `stock_financial_report_sina` 逐标的资产负债表 vs 东财全市场快照，容差 1%，可复现 `scripts/verify_balance_sheet.py`）：

| 抽样 | 报告期 | 比对笔数 | 一致 | 不一致 | 未验证 | 退出码 |
|---|---|---|---|---|---|---|
| 60 只（seed 52） | 2026Q1/2025Q4/2025Q3/2024Q4 | 240 | 240 | 0 | 0 | 0 |
| 150 只（seed 7） | 2026Q2/2025Q1/2023Q4 | 446 | 446 | 0 | 0 | 0 |
| 12 只**资不抵债**专项 | 2026Q3/2026Q2/2025Q3/2021Q4/2020Q4/2016Q1 | 71 | 71 | 0 | 0 | 0 |

第三行是给「负债合计 > 资产总计」的 217 只标的做的反例抽查（000016/000056/000155/000410/000504/000505/000509/000523/000566/000609/000610/000615，多为 ST）——新浪给的是同样的极端值 ⇒ 不是字段错位或单位错，是真资不抵债。

产物：`logs/verify_balance_52.log`、`logs/verify_balance_52b.log`、`logs/verify_balance_52c.log`。

### 记录 2：`debt_ratio` 可算 + #15 漏斗复跑（基准 2026-10-30，与票 51 同一天）

`meta` 当日截面 5,569 行：**`debt_ratio` 非空 5,217**（票 51 实测 0）、`roe` 4,955、`circ_mv` 5,569、`industry` 5,215。产物 `logs/funnel52.log`（`scripts/audit_filter_funnel.py --date 2026-10-30 --show-list 3`，按主链路口径只跑同名最新 active 配置）。

**#15 `价值低估值v1`（v3）**：5,569 → 候选 **382** → 榜 **30 条**（此前 0 条）。首次失败原因分布：

```
{roe: 3836, mktcap: 1024, limit: 138, industry: 100, debt_ratio: 67, st: 22}
```

`debt_ratio` 从「449 只全部淘汰（NaN 冒充不合格）」变成 **67 只按真实比率 >0.7 淘汰**——票面要的区分成立。候选 382 只里打分项有值：`pe_ttm` 83 / `pb` 83 / `roe_ttm` 382（全市场宽度 328 / 382 / 5,014）⇒ **榜单能出，但质量仍受 `daily_valuation` 宽度 383 只的上限约束**（票 04/08，本票不解决）。

其余 8 个同名最新 active 配置当日（本票记录时点共 9 个 active 配置；票 51 把 #23/#24 全部版本转 draft 后，主链路口径为 7 个，票 53 的复跑实测按 7 个记录）：#2/#14/#16/#17/#21 出榜 15~30 条，`机构抱团#18` 仍 **0 条**，原因与票 51 不一致 7 完全一致（`factor_min` 三元组全市场交集 0：`pe_pct_3y` 淘汰 76、`turnover_low` 淘汰 40），**与本票的缺失字段无关** ⇒ 归票 53。

### 记录 3：失败关闭的语义与当日实况

`apply_filters` / `filter_universe` 的判据是「该过滤项所需 meta 列是否**至少有一个值**」：

| 情形 | 本票之前 | 本票之后 |
|---|---|---|
| 列存在但整列无值（`debt_ratio` 全 NaN） | 全部候选记 `excluded[debt_ratio]` ⇒ 空榜 | **跳过该过滤项**，`unavailable=["debt_ratio"]`，候选保留 |
| 列有值、个别标的缺值 | 该标的排除 | 不变（仍排除，覆盖率问题） |
| 列根本不存在 | `ValueError` | 不变（契约破了，不是缺数据） |
| 因子阈值硬约束当日整列无值 | 全部候选排除 | 跳过并上报 `factor:<name>` |

上报链路：`FilterResult.unavailable` → `ConfigurableStrategy.last_filter` → signals detail `filter_unavailable`（按策略名）+ `ctx.filter_unavailable[strategy_id]` → publish detail `unreliable` + `unreliable_reason` → `pipeline_run.steps`（JSONB）→ `check_signals` 的 `ok=False` + 告警文本 → API `SignalsResponse.filter_unavailable`。

**当日实况：9 个策略 0 个上报 `filter_unavailable`**（`logs/funnel52.log` 逐个配置跑过，无「不可判定」行）——即现在 #18 的 0 条榜是真实的阈值不可满足，不是被跳过掩盖。因此这条链路的真实数据触发只能靠单测固定（`test_backend_signals_reports_filter_unavailable`、`test_backend_publish_marks_list_unreliable`、`test_freshness_alerts_on_unavailable_filters`、`test_api_signals_surface_filter_unavailable`——后者用真实 `pipeline_steps`/`filters_unavailable` 从 steps JSONB 一路跑到 `SignalsResponse.filter_unavailable`），本票不把它记为「已用真实数据验证过告警发送」。

### 记录 4：测试（`tests/test_ticket52.py`，32 项）

- 整列 NaN ⇒ 不淘汰且上报（`debt_ratio`、`roe`、涨跌停需两列都空才不可判定）；列不存在 ⇒ 仍 `ValueError`。
- 部分 NaN ⇒ 仍排除该标的且不算不可判定；全部有值 ⇒ 与改前行为一致（回归）。
- 因子阈值：当日整列无值 ⇒ `factor:pe_ttm` 跳过并上报；单标的缺值 ⇒ 排除；全有值 ⇒ 回归。`last_filter` 暴露。
- 主链路：signals detail、publish `unreliable`/`unreliable_reason`、干净运行时无 `unreliable`。
- 新鲜度：有不可判定时 `check_signals.ok=False` 且 detail 列出策略名+条件名；无则通过。
- API：同一份 `pipeline_run.steps` 里的 `publish.detail.unreliable` 经 `filters_unavailable` → `PgRepository.signals()` 落为 `filter_unavailable`，并可被 `SignalsResponse` 反序列化；干净运行时该字段为 `[]`。
- 解析/入库：字段口径与单位、列变更报错、无效行丢弃、空表返回空；`store_balance_sheet` 的更新/新建/法定截止日回退/标的缺失跳过；`ingest_period` 空返回与无一有效抛错；`main()` 空返回 ⇒ 1 且不写进度、有效 ⇒ 0 且写进度。

全量 `pytest`：**853 → 885 通过**（`tests/test_ticket52.py` 32 项，基线 `--ignore` 实测 853），0 skip；`ruff check .` 全绿。
> 更正：本行原记「925 通过，5 skip」为误抄——925 是票 51 的因子厚度天数，不是用例数；2026-11-03 复跑实测 885 passed / 0 skipped。

### 已知限制（不在本票范围）

1. 东财「按报告期」快照只给**当前披露值**，不带追溯调整历史 ⇒ 同一 (symbol, report_period) 的多版本行会被写入同一资产/负债值（含公告日更早的那一行）。`debt_ratio` 因此不是严格 PIT 的历史快照；要严格 PIT 需要逐标的历史报表接口。
2. 2016Q1 之前的报告期未回补（`--since-year 2016`），更早的历史区间 `debt_ratio` 仍为空 ⇒ 老区间回测的硬过滤会走「整列无值跳过」路径并在 API 上报，而不是清零候选。
3. `daily_valuation` 宽度 383 只（票 04/08）仍限制 #15 榜单质量。
4. 63 个源侧标的不在 `stock` 表（主要是 B 股与新三板代码），计入 `skipped` 未入库。


## 范围边界

不改出厂阈值（那是票 53）；不做 PIT 前视（`_financial_meta` 已按 `avail_date <= trade_date` 取最新报告期，本票只补字段）。
