# 51: 因子历史厚度与当日宽度审计

**What to build:** 把「因子算过没有」拆成两个可各自验收的量——**厚度**（该因子有多少个交易日分区）与**宽度**（当日截面覆盖多少只标的），用实测数据给每个薄因子定位根因，并区分「可以重算补回来」与「上游本来就这么宽」。票 33 的新鲜度只问「当日有没有文件」，看不出这两类静默缺口：一个 2026-10-31 注册、只算过一天的因子，和一个月来每天在算的因子，在告警里长得一样。

**Blocked by:** 31 因子注册 bootstrap；33 血缘/experiment_log/新鲜度；03/09 全市场日线补采（10-31 只有 339 只宇宙是本票的起因）

**Status:** done（验收 3/4/5/6 已达成并实测；验收 1/2 受 `daily_valuation` 宽度上限与日线起点上限约束未达标，已如实记录，后续拆为票 52/53/54/55）

## 为什么会漏

全市场日线回补（M4 的票 03/09 补采）把 `data/daily` 的 symbol 分区从 **339 个**（10-31 写入）扩到 **60,018 个**（11-02 写入）。回补之后没有任何一步重算过 10-31 那批因子，于是「日线有 5,569 只、因子截面只有 336 只」这种状态可以无限期存在，而主链路、榜单、回测都只看见那 336 只。

## 口径（可复现）

- 厚度：`data/factors/<name>/date=YYYY-MM-DD.parquet` 的分区个数、首末日 —— `quant/pipeline/freshness.py:factor_history`。
- 宽度：该因子最新分区的行数 / 去重 symbol 数。
- 上游：PG 各表的行数、去重日期数、min/max 日期。
- 宇宙基准：`data/daily` 中当日有 bar 的 symbol 数，实测（duckdb 全量扫 `year=*` 分区）：

| 日期 | 有 bar 标的 | 日期 | 有 bar 标的 |
|---|---|---|---|
| 2023-01-03 | 4,438 | 2025-09-01 | 5,122 |
| 2023-06-30 | 4,564 | 2026-01-15 | 5,151 |
| 2024-01-02 | 4,664 | 2026-06-30 | 5,183 |
| 2024-07-01 | 4,698 | 2026-10-29 | 5,568 |
| 2025-01-02 | 5,064 | 2026-10-30 | 5,569 |

  `stock` 表 5,912 只、当日有分区文件 5,579 个（`check_daily` 的分母）——三个数各不相同，宽度占比必须写明用哪一个。

## 实测表一：问题现场（2026-11-02 19:54，主链路 factors 步骤之前）

| 因子 | 厚度(天) | 首日→末日 | 10-30 行数 | 引用它的启用策略（同名最新版本） | 类别 |
|---|---|---|---|---|---|
| momentum_20 | 431 | 2023-11-29→2026-10-30 | **336** | M3演示/多因子综合/动量反转/龙头战法/趋势跌停反包 | A |
| ma_cross | 280 | 2025-09-01→2026-10-30 | **336** | 动量反转 | A |
| rsi_14 | 280 | 2025-09-01→2026-10-30 | **336** | 动量反转 | A |
| turnover_5d | 280 | 2025-09-01→2026-10-30 | **336** | 多因子综合 | A |
| turnover_low | 280 | 2025-09-01→2026-10-30 | **336** | 机构抱团 | A |
| limit_shakeout | 280 | 2025-09-01→2026-10-30 | **336** | 涨停洗盘（在 filters/reason 中引用，打分项已改 rps_120） | A+状态 |
| pe_pct_3y | 280 | 2025-09-01→2026-10-30 | 308 | 机构抱团 | A＋宽度上限 |
| roe_stable_8q | 280 | 2025-09-01→2026-10-30 | 4,788 | 机构抱团 | A |
| pe_ttm | 280 | 2025-09-01→2026-10-30 | **10** | 价值低估值 | A＋宽度上限 |
| pb | 280 | 2025-09-01→2026-10-30 | **20** | 价值低估值 | A＋宽度上限 |
| roe_ttm | 280 | 2025-09-01→2026-10-30 | 173 | 多因子综合/价值低估值 | A |
| rps_120 | 280 | 2025-09-01→2026-10-30 | 5,187 | 涨停洗盘、RPS 动量突破 | 厚度 OK |
| rps_breakout | 280 | 2025-09-01→2026-10-30 | 5,007 | RPS 动量突破 | 厚度 OK |
| limit_down_reversal | 160 | 2025-09-03→2026-10-30 | **7** | 趋势跌停反包 v4#23 的 0.3 权重打分项 | 状态冲突 |
| volume_ratio_5 | 15 | 2026-10-12→2026-10-30 | 5,188 | （无） | B |
| profit_yoy | 15 | 2026-10-12→2026-10-30 | 5,015 | （无） | B |
| lhb_net | 10 | 2026-10-19→2026-10-30 | 73 | （无） | B |
| break_rate | 15 | 2026-10-12→2026-10-30 | 5,226 | （无） | C |
| emotion_cycle | 15 | 2026-10-12→2026-10-30 | 5,226 | （无） | C |
| limit_up_state | 15 | 2026-10-12→2026-10-30 | 47 | （无） | C |
| limit_up_status | 2 | 2026-10-29→2026-10-30 | 78 | 多因子综合、龙头战法 | C |
| seal_quality | 14 | 2026-10-13→2026-10-30 | 47 | （无） | C |
| margin_change_5d | 15 | 2026-10-12→2026-10-30 | 2,117 | 多因子综合 | C |
| leader_rank | **1** | 2026-10-30 | 262 | 龙头战法 | C |
| sector_strength | **1** | 2026-10-30 | 262 | 龙头战法 | C |
| turnover_agg | **1** | 2026-10-30 | 262 | （无） | C |

宇宙基准：当日 `data/daily` 有 bar 的标的 **5,569** 只（`stock` 表 5,912 只）。

## 实测表二：主链路 18 日重算之后（2026-11-02 20:47）

主链路 `factors` 步骤重写 24 个 active 因子 × 18 个交易日（1,260,344 行、`skipped_names=["limit_down_reversal"]`），当日宽度即恢复：

| 因子 | 10-30 行数（前→后） | 厚度（前→后） |
|---|---|---|
| momentum_20 | 336 → 5,218 | 431（不变，本就每日在算） |
| ma_cross | 336 → 5,189 | 280 |
| rsi_14 | 336 → 5,220 | 280 |
| turnover_5d | 336 → 5,567 | 280 |
| turnover_low | 336 → 5,574 | 280 |
| roe_ttm | 173 → 5,014 | 280 |
| roe_stable_8q | 4,788 → 4,862 | 280 |
| rps_120 | 5,187 → 5,184 | 280 |
| pe_ttm | 10 → 328 | 280 |
| pb | 20 → 382 | 280 |
| pe_pct_3y | 308 → 308 | 280 |
| leader_rank / sector_strength / turnover_agg | 262 → 3,030 | **仍 1 天** |
| volume_ratio_5 / profit_yoy / lhb_net / limit_up_state / emotion_cycle / limit_up_status | 5,188 / 5,014 / 73 / 47 / 5,575 / 78 | 15→18、15→18、10→18、15→18、15→18、2→15 |
| break_rate / seal_quality | 5,226 → 5,575 / 47 → 47 | 15（不变）/ 14（不变） |
| margin_change_5d | 2,117（不变） | 15 |
| limit_shakeout | **336（分区停在 10-31 04:53）** | 280 |
| limit_down_reversal | **7（分区停在 10-31 04:53）** | 160 |

即：**当日宽度问题在主链路里会自愈，历史厚度与「非 active 因子」不会**——这正是 A 类因子对回测仍然只有 336 只、`涨停洗盘`/`趋势跌停反包` 仍在读 10-31 旧分区的原因。A/B 类的历史区间由下面的重算作业补。

## 实测表三：本票重算之后（2026-11-02 21:25，`scripts/recompute_factors` 两批作业，全部零失败）

厚度 = 分区交易日数；空洞 = 首末日之间交易日历开市但无分区的天数；宽度占比分母用上表当日有 bar 标的数。

| 因子 | 厚度 | 区间 | 空洞 | 2025-09-01 宽度 | 2026-10-29 宽度 | 结论 |
|---|---|---|---|---|---|---|
| ma_cross | 925 | 2023-01-03→10-30 | 0 | 5,094（99.5%） | 5,188（93.2%） | 达标 |
| momentum_20 | 925 | 2023-01-03→10-30 | 0 | 5,126（100.1%） | 5,223（93.8%） | 达标（原 431 天里 2023-11→2025-08 是**单标的分区**，厚度虚高） |
| rsi_14 | 925 | 2023-01-03→10-30 | 0 | 5,129（100.1%） | 5,225（93.8%） | 达标 |
| turnover_5d | 925 | 2023-01-03→10-30 | 0 | 5,114（99.8%） | 5,566（100.0%） | 达标 |
| turnover_low | 925 | 2023-01-03→10-30 | 0 | 5,129（100.1%） | 5,575（100.1%） | 达标 |
| volume_ratio_5 | 925 | 2023-01-03→10-30 | 0 | 5,089（99.4%） | 5,187（93.2%） | 达标（原 15 天） |
| rps_120 | 925 | 2023-01-03→10-30 | 0 | 5,088（99.3%） | 5,189（93.2%） | 达标 |
| rps_breakout | 925 | 2023-01-03→10-30 | 0 | 4,802（93.8%） | 5,006（**89.9%**） | 厚度达标，末日宽度差 0.1pt 未过 90% 线 |
| profit_yoy | 925 | 2023-01-03→10-30 | 0 | 5,016（97.9%） | 5,016（90.1%） | 达标（原 15 天） |
| roe_ttm | 925 | 2023-01-03→10-30 | 0 | 5,016（97.9%） | 5,016（90.1%） | 达标 |
| roe_stable_8q | 925 | 2023-01-03→10-30 | 0 | 4,847（94.6%） | 5,010（90.0%） | 末日达标；2023-01-03 仅 46 只（8 个季度 PIT 爬坡） |
| pe_ttm | 925 | 2023-01-03→10-30 | 0 | 313（6.1%） | 331（5.9%） | 厚度达标；宽度受 `daily_valuation` 上限（当日 383 只） |
| pb | 925 | 2023-01-03→10-30 | 0 | 353（6.9%） | 382（6.9%） | 同上，382/383 = **99.7%** 估值覆盖 |
| pe_pct_3y | 674 | 2024-01-15→10-30 | 0 | — | 312（5.6%） | 3 年分位窗口爬坡；312/383 = **81.5%** 未过线 |
| lhb_net | 925 | 2023-01-03→10-30 | 0 | 58（1.1%） | 62（1.1%） | 事件类：每日上榜 ~60–90 只，**不是缺陷**（原 10 天） |
| break_rate | 15 | 2026-10-12→10-30 | 0 | — | 5,575（100.1%） | C：`limit_pool` 只保留 15 天 |
| emotion_cycle | 18 | 2026-09-30→10-30 | 0 | — | 5,575（100.1%） | C：同上 |
| limit_up_state | 18 | 2026-09-30→10-30 | 0 | — | 39（0.7%） | C：同上 |
| limit_up_status | 15 | 2026-10-12→10-30 | 0 | — | 64（1.1%） | C：同上 |
| seal_quality | 14 | 2026-10-13→10-30 | 0 | — | 39（0.7%） | C：同上 |
| margin_change_5d | 15 | 2026-10-12→10-30 | 0 | — | 2,118（38.0%） | C：`margin_trading_detail` 只保留 20 天 |
| leader_rank / sector_strength / turnover_agg | 各 1 | 2026-10-30 | 0 | — | — | C：`concept_member` 仅 1 个快照，3,030 只 |
| limit_shakeout | 280 | 2025-09-01→10-30 | 0 | 334（6.5%） | 336（6.0%） | **未重算**（registry `retired`，`recompute_factors` 拒绝非 active）→ 仍是 336 只宇宙 |
| limit_down_reversal | 160 | 2025-09-03→10-30 | **118** | — | 2（0.0%） | **未重算**（`review`），118 个空洞 |

## 上游实测（决定「能不能重算出来」）

| 表 | 行数 | 去重日期 | 区间 | 最新日宽度 |
|---|---|---|---|---|
| `top_traders` | 166,841 | 2,872 | 2015-01-05→2026-10-30 | 当日 73 只上榜 |
| `financial_report` | 198,635 | 892 个公告日 | 2016-04-09→2026-10-31 | — |
| `daily_valuation` | 320,553 | 925 | 2023-01-03→2026-10-30 | **383 只** |
| `stock_status` | 539,375 | 925 | 2023-01-03→2026-10-30 | **594 只/日**（去重 629 只） |
| `margin_trading_detail` | 42,255 | 20 | 2026-09-28→2026-10-30 | 2,118 条 |
| `limit_pool` | 1,169 | 15 | 2026-10-12→2026-10-30 | 78 条 |
| `concept_member` | 10,619 | 1 | 2026-10-30 | 1 个快照 |
| `fund_flow` | 5,217 | 1 | 2026-10-30 | 1 个快照 |
| `board_snapshot` | 0 | 0 | — | 未接入 |

## 分类结论

- **A 类｜回补前算的，重算即可修好（已修）**：`momentum_20 ma_cross rsi_14 turnover_5d turnover_low pe_ttm pb roe_ttm pe_pct_3y roe_stable_8q rps_120 rps_breakout` → 2023-01-03→2026-10-29 全部重算，厚度 925 天（`pe_pct_3y` 674 天）、零空洞。
- **B 类｜注册后没回补历史，重算即可修好（已修）**：`volume_ratio_5 profit_yoy lhb_net` → 同样回到 2023-01-03，925 天、零空洞。原票面写的「`lhb_net` 应回到 2015-01-05」不成立：因子面板的地基是 `data/daily`（2023-01-03 起），`top_traders` 的 2015 年历史没有对应的 bar 面板可算。
- **C 类｜上游结构性上限，重算不能解决，只能逐夜累积**：`limit_pool` 只有 15 天 ⇒ `limit_up_state limit_up_status break_rate emotion_cycle seal_quality`；`margin_trading_detail` 只有 20 天 ⇒ `margin_change_5d`；`concept_member` 只有 1 个快照 ⇒ `leader_rank sector_strength turnover_agg`；`fund_flow` 只有 1 天 ⇒ `main_net_flow_5d`（票 30 已转 review + pin）；`board_snapshot` 0 行。
- **宽度上限，不是 A/B 类**：`daily_valuation` 当日只有 383 只、`stock_status` 当日 594 只（受 baostock 封禁 + 估值逐票抓取限制，见票 04/08），所以 `pe_ttm pb pe_pct_3y` 的面板**天生就窄**，重算只补厚度不补宽度。
- **事件类，宽度小是正确语义**：`lhb_net`（每日 60–90 只上榜）、`limit_up_state/limit_up_status/seal_quality`（涨停池 39–78 只）——不能用「≥90% 宇宙」套它们，见下面的验收口径修正。

## 顺带暴露的七个不一致

1. **因子状态 vs 策略引用（自动降权的漏清理）**：`quant/factor/lifecycle.py` 的月度任务会改 `config.factors` 权重，却不动 `config.filters.factor_min/factor_max`。票 37 的 2026-10-31 04:57 流水实测：`limit_down_reversal` `active→review`（RankIC 0.258 / IR 0.354，连续 3 月不达标）并把 #22/#23 的权重 0.6→0.3；`limit_shakeout` `active→retired`（RankIC 0.0002 / IR 0.003，连续 7 月）并把 #24 权重 0.7→0。**（本票前文曾把这两个状态记反，以此流水为准。）** 结果：#23 的 `factor_min[limit_down_reversal]≥1.0` 与 #24 的 `factor_min[limit_shakeout]≥1.0` 都还在——主链路对非 active 因子是「跳过计算」（`quant/pipeline/backend.py:249`），过滤值取自最后一次落盘的旧分区，策略照跑、照出榜（#24 出 1 条），但没人能看出门槛是死的。
2. **新鲜度的策略口径**：`_active_strategy_ids` 原先取**全部** active 配置（22 个，含同名 v1/v2），而主链路按「同名最新 active 版本」跑榜（9 个），导致天天误报漏榜；`check_signals` 原先把「跑通了但过滤后 0 条」也算漏跑。两处均已按主链路口径修正，0 条榜单改由当日 `pipeline_run` 的 publish 明细背书。（这里的 9 个是本票记录时点的实测数；下方「策略状态裁决」把 #23/#24 全部版本转 draft 后为 7 个，票 52/53 沿用的「同名最新 active 配置」口径即为 7 个。）
3. **rolling `min_periods < window` ⇒ 停牌日也有因子值**：`turnover_low` 等因子用 `rolling(20, min_periods=5).mean()`，当日 NaN 只要窗口内有 5 个有效值就出值。实测 2025-09-01：当日有 bar 的 5,122 只，`turnover_low` 有值 5,129 只，其中 **7 只当日无 bar**（`002516.SZ 002633.SZ 301040.SZ 603213.SH 603359.SH 688110.SH 688478.SH`）——即 0.14% 的截面值是「拿停牌前的均值冒充今日」。基本面类同理（`profit_yoy` 5,016 只里 105 只当日无 bar，那是 PIT 面板的正常 carry-forward，语义可接受；量价类不行）。撮合端无 bar 不会成交，所以不直接污染净值，但会占用 top-N 名额、并让截面分位失真。修法需要决策（`min_periods=window` 会砍掉上市初期样本），本票只记录，另开票处理。
4. **bootstrap 覆写生命周期状态（2026-11-03 本票补 C 类标注时踩到）**：`register_factor` 的 UPDATE 原本带 `status = %s`，值取自装饰器默认 `active`；`plan_bootstrap` 也把 `old.status != spec.status` 算作变更。于是**任何一次 `scripts.bootstrap_factors` 都会把自动降权写进库的 `review`/`retired` 改回 `active`**，且因为属于 meta 级变更**不升 version**——没有任何痕迹。实测漂移清单（`factor_lifecycle_log` 最新记录 vs `factor_registry`）：`limit_down_reversal` review→active、`main_net_flow_5d` review→active（pin 位还在）、`limit_shakeout` retired→active、`rps_120` retired→active，共 4 个。修法：status 只在新建时取装饰器值，之后归生命周期模块管；已按日志恢复数据并补 4 条 `action=restore_status` 审计行。
5. **`apply_filters` 对整列无值的过滤项不失败关闭**：`filters.py:120` 写的是 `debt.isna() | (debt > max)`——NaN 一律判「排除」。当上游字段整列为空（见下条）时，这个条件等价于「全市场淘汰」，而策略照常出「0 条榜单」，日志里没有任何一行说「过滤器 `debt_ratio_max` 因数据缺失淘汰了全部候选」。实测：#15 的 449 只候选全部死在这一条上。缺数据应当是「该过滤条件无法判定」，不是「所有股票都不合格」。
6. **票 27 的资产负债表字段从未真实落库**：`financial_report` 198,635 行里 `revenue` 195,093 / `net_profit` 198,464 / `roe` 193,083 非空，但 **`total_assets` 与 `total_liab` 均为 0 行非空**。`backend._financial_meta`（`quant/pipeline/backend.py:771`）用 `liab / assets` 算 `debt_ratio`，因此该列**恒为全 NaN**——所有依赖资产负债率的出厂过滤器都在按第 5 条的路径静默清零候选。
7. **出厂配置的 `factor_min` 三元组在全市场不可满足**：2026-10-30 全市场实测 `pe_pct_3y ≥ 0.6` 162 只、`turnover_low ≥ 0.4` 3,345 只、`roe_stable_8q = 1` 58 只，**三者交集 0 只**（两两交集：`pe_pct_3y∩turnover_low` 3 只、`pe_pct_3y∩roe_stable_8q` 18 只）。这与厚度无关——即使数据齐到 925 天，#18 也永远出不了榜；配置校验（票 18 的 `validate`）没有「阈值可满足性」这一项。**（→ 票 53）**

## 不一致 5/6 的闭环结论（票 52，2026-11-03）

- **不一致 6 关闭**：`scripts/ingest_balance_sheet.py` 用东财 `stock_zcfz_em`「按报告期」全市场快照逐季回补 2016Q1→2026Q3（43/43 期成功、退出码 0），`financial_report` 现在 207,720 行中 `total_assets`/`total_liab` 非空 **201,890 行 / 195,177 个 (symbol, period) 对**（本票实测为 0），来源与抓取时间单独记在 `balance_source`/`balance_fetched_at`，不覆写利润表的 `source`/`announce_date`。异源核对：新浪逐标的报表 vs 入库值，60 只×4 季（240 笔）与 150 只×3 季（446 笔）+ 资不抵债专项 12 只（71 笔）共 **757 笔全部在 1% 容差内一致，0 不一致 / 0 未验证**。字段口径为**资产总计 / 负债合计**（非流动负债）。
- **不一致 5 关闭**：`apply_filters`/`filter_universe` 现在区分「整列无值 ⇒ 该过滤项不可判定，跳过并上报 `filter_unavailable`」与「单标的缺值 ⇒ 仍按原语义排除」；列根本不存在仍然报错。上报贯穿 `pipeline_run.steps`（signals 的 `filter_unavailable`、publish 的 `unreliable` + `unreliable_reason`）→ 新鲜度 `check_signals`（有不可判定即 `ok=False` 并列策略名+条件名）→ API `SignalsResponse.filter_unavailable`。
- **#15 死榜原因按预期消失（同日复测）**：宇宙 5,569 → 候选 **382**（此前 0）→ 榜 **30 条**（此前 0 条）。`debt_ratio` 淘汰数由「449 只全灭」变成 **67 只按真实比率 >0.7 淘汰**；当日截面 `debt_ratio` 非空 **5,217**（此前 0）。#15 榜单质量仍受 `daily_valuation` 宽度 383 只限制（票 04/08），但榜单是否存在已与该宽度无关。
- **#18 不受本票影响，仍 0 条**：排除分布 `{mktcap 2913, roe 2269, limit 138, industry 111, st 22, factor:pe_pct_3y 76, factor:turnover_low 40}` 与本票实测一致——它是第 7 条（阈值三元组不可满足），不是第 5/6 条。当日 9 个同名最新 active 配置**没有一个上报 `filter_unavailable`**，所以「硬过滤跳过」并没有在替 #18 遮羞。
- 详细数据、命令与产物见票 52《验收记录（2026-11-03）》。

## 交付

- `quant/pipeline/freshness.py`：`factor_history()`（首末日 + 交易日数）、`check_factors(..., min_history_days=)` 在 detail 里列出「历史最薄」的三个因子与 `<N 天` 计数；`_active_strategy_ids` 改同名最新；`check_signals` 认 publish 明细。
- `scripts/check_freshness.py`：`--min-history-days`。
- `quant/factor/lifecycle.py`：`_filter_ref_adjustments()` —— retired 因子的硬过滤随权重一并摘掉（`action=remove_filter:<bound>`，阈值记入明细而不是塞进权重列）；`_review_filter_refs()` 只对 review 因子报 `stale_filter_ref`（放宽准入是策略作者的决定，不由指标任务代劳），落 `strategy_changes` 并 `logger.warning`。
- `tests/test_ticket37.py`：新增 `test_retired_factor_hard_filter_is_dropped`、`test_review_keeps_hard_filter_but_flags_it`、`test_run_lifecycle_saves_filter_removal`、`test_run_lifecycle_flags_review_filter_ref_without_new_version`（22 项通过）。
- 策略状态裁决（实测 `set_strategy_status`，可逆）：#23 `趋势跌停反包` 全部版本（12/20/23）与 #24 `涨停洗盘` 全部版本（11/19/24）转 `draft`。注意只改最新版本无效——`_active_configs`/`_active_strategy_ids` 取「同名最新 **active** 版本」，留着 v1/v2 active 会退回旧配置继续跑；实测只改最新版后仍剩 9 个 active，改完全部版本才是 7 个。
- **C 类标注落库（2026-11-03）**：`factor_registry` 新增 `metadata jsonb`（`scripts/bootstrap_db.sql`），`register_factor` 读写 metadata，`FactorSpec.metadata` 由装饰器带入；9 个结构性上限因子在装饰器里注明 `coverage_class` + `coverage_note`：`structural` = `limit_up_state limit_up_status break_rate seal_quality emotion_cycle margin_change_5d sector_strength leader_rank turnover_agg`（`main_net_flow_5d` 同族，随票 30 review），`width_cap` = `pe_ttm pb pe_pct_3y`，`event` = `lhb_net`。`bootstrap.plan_bootstrap` 把 metadata 变更视为 meta 级（不升 version），因此重跑 bootstrap 只刷新标注。
- **新鲜度按类别豁免厚度门禁**：`quant/pipeline/freshness.py:check_factors(..., thickness_exempt=)`——豁免只作用于「历史厚度 <N 天」，**当日分区缺失一律照旧告警**；`check_freshness`/`check_and_alert` 在 `min_history_days > 0` 时用新函数 `_structural_factor_names(conn)`（`registry.factor_names_by_coverage_class`，`WHERE status='active' AND metadata->>'coverage_class'='structural'`）自动解析豁免名单；`scripts/check_freshness.py` 加 `--strict-thickness` 逃生阀（演练/排障时取消豁免）。
- `quant/factor/registry.py` + `quant/factor/bootstrap.py`：status 归生命周期模块所有（见不一致 4），bootstrap 不再覆写；`factor_names_by_coverage_class()` 供 SQL 侧按类别取名单。
- `tests/test_ticket33.py`：新增 4 项（豁免生效、豁免不放过缺分区、名单查询走 `coverage_class`+`status='active'`、`check_freshness` 自动解析豁免），24 项通过。
- `tests/test_ticket31.py`：原 `test_bootstrap_reactivates_without_version_bump` 断言的正是错误行为，改写为 `test_bootstrap_preserves_lifecycle_status`，并新增 `test_bootstrap_updates_metadata_without_touching_status`；`test_plan_bootstrap_classification` 增断「仅 status 不同 ⇒ skipped」。
- `tests/test_ticket10.py`：`test_version_auto_increment_on_change` 增断 UPDATE SQL 不含 `status`。
- 全量 `pytest`：**848 → 853 通过**（本次改动新增 5 项用例），`ruff check .` 全绿。
- `scripts/run_anchor_backtest.py`（新）：真实数据锚点回测一键入口（`--start/--end/--benchmark/--threshold/--output`；退出码 0 达标 / 1 未达标 / 2 数据不足），报告 `data/reports/anchor_real_<end>.json` 携带 `code_version`、覆盖只数、基准交易日数与分项诊断。票 51 验收 5 与票 55 的复现都走它。

## 验收条件

- [ ] A+B 类 15 个因子（`ma_cross momentum_20 pe_pct_3y pe_ttm pb profit_yoy rps_120 rps_breakout roe_stable_8q roe_ttm rsi_14 turnover_5d turnover_low volume_ratio_5 lhb_net`）按 2025-09-01→2026-10-29 重算完成，重算后逐因子在区间内的**日分区行数 ≥ 当日有 bar 标的数的 90%**（基准 5,569 的 90% ≈ 5,012；`pe_*`/`pb` 受宽度上限约束，按「≥ 当日 `daily_valuation` 行数的 90%」验收）。**（2026-11-03 复核：15 个中 12 个达标；未达标 3 个 = `rps_breakout` 5,006/5,568=89.9%、`pe_ttm` 331/383=86.4%（10-29）、`pe_pct_3y` 312/383=81.5%，均差在宽度侧而非厚度侧，厚度已 925 天/零空洞）**
- [ ] B 类 3 个因子回补到上游允许的最早日：`volume_ratio_5`→2023-01-03、`profit_yoy`→首个可用公告日、`lhb_net`→2015-01-05；回补区间内不得留空洞交易日。
- [x] C 类因子在票面与 `factor_registry` 注明「结构性上限」，新鲜度对它们不按 A/B 门槛告警（否则天天响）。**（2026-11-03 达成，见下方记录）**
- [x] `limit_down_reversal` / `limit_shakeout` 与引用它们的启用策略状态取齐（因子转 active 并回补，或策略转 draft），并把决策写进本票。**注意**：`recompute_factors` 拒绝非 active 因子，状态决策是这两个因子能被重算的前置条件。**（2026-11-02 决策 = 引用方转 draft；2026-11-03 顺带查出 bootstrap 会覆写 status，见不一致 4）**
- [x] 重算完成后跑一次锚点回测（票 19），记录相关性是否越过 0.95；**不越过则另开归因票，不得把「厚度过薄」当作已验证的唯一原因**。**（2026-11-03 实测：等权 0.9313 未过 ⇒ 归因票 55 已开并于 2026-11-04 收敛：厚度假设排除，缺口是权重口径，复权嫌疑是启发式假阳性，见「验收 5 归因结论」）**
- [x] 价值低估值v1#15、机构抱团v2#18 当日 0 条榜单的归因（`pe_ttm/pb/pe_pct_3y` 宽度 383 只 vs 过滤阈值）实测确认或排除。**（2026-11-03 实测：票面假设**不成立**，两个 0 条各有各的原因，见下）**

## 验收记录（2026-11-02）

- 已实测并落表（本票两张实测表全部来自当日文件与当日库内查询，不是估计）。
- 新鲜度门禁上线：`--date 2026-10-30 --min-history-days 60` 输出「24 个因子当日齐备（历史最薄：leader_rank 1 天、sector_strength 1 天、turnover_agg 1 天）；历史 <60 天的有 12 个」；`daily` 项 5,569/5,579（99.8%）通过；`signals` 项修正后为「9 个策略当日齐备，其中 3 个榜单为空（主链路已跑，publish 记录 0 条）」。
- A+B 类重算已启动：`scripts/recompute_factors --start 2025-09-01 --end 2026-10-29 --names <15 个>`（回看 1,150 天、5,604 只标的），结果待回填本票。
- 未通过项：C 类依赖上游快照逐夜累积，本票无代码可解；`stock_status`/`daily_valuation` 宽度受 baostock 封禁限制（票 04/08）。

## 验收记录（2026-11-03）

### 验收 3：C 类标注 + 新鲜度分族门禁（达成）

落库后 `factor_registry.metadata->>'coverage_class'` 实测分布（27 个在册因子 = `structural` 10 行 / `width_cap` 3 / `event` 1 / 未标注 13；按 `status='active'` 过滤后是 9 / 3 / 1 / 10）：`structural` = `break_rate emotion_cycle leader_rank limit_up_state limit_up_status margin_change_5d seal_quality sector_strength turnover_agg`（第 10 行 `main_net_flow_5d` 同族但已 review，不进豁免名单）、`width_cap` = `pe_ttm pb pe_pct_3y`、`event` = `lhb_net`，其余 13 行不标注（A/B 类，照旧受厚度门禁）。

同一交易日、同一门槛（`--date 2026-10-30 --min-history-days 250`）两种口径对照，全部为命令实测输出：

| 口径 | status | factors 项 detail | 退出码 |
|---|---|---|---|
| 默认（按类别豁免） | **ok** | 「23 个因子当日齐备（历史最薄：leader_rank 1 天、sector_strength 1 天、turnover_agg 1 天）；**结构性上限豁免 9 个**：leader_rank, sector_strength, turnover_agg, seal_quality, break_rate, limit_up_status, margin_change_5d, emotion_cycle」 | 0 |
| `--strict-thickness` | **fail** | 「23 个因子当日齐备（…）；**历史 <250 天的有 9 个**」，`failures=["factors"]` | 1 |

即：天天响的 9 个薄因子恰好就是 9 个结构性上限因子，豁免名单与实测完全重合；关掉豁免门禁照旧报，说明豁免不是把门禁拆了。当日分区缺失仍对所有因子生效（`tests/test_ticket33.py::test_thickness_exempt_does_not_waive_missing_daily_partition`）。产物：`logs/freshness_exempt.log`、`logs/freshness_strict.log`。

回归中顺手抓到的两个真缺陷（都已在代码里改掉，不是测试桩问题）：
- `emotion_cycle` 的 `metadata["states"]` 用 int 做键，jsonb 存进去键变字符串 ⇒ **每次 bootstrap 都把它判成「定义变更」并重写一遍**（永不幂等）。改成字符串键后 27 个因子全量校验 JSON 往返稳定。
- 不一致 4 的 status 覆写：本次给 C 类补标注而重跑 bootstrap 时，实测把 `limit_down_reversal`/`main_net_flow_5d` 的 `review` 与 `limit_shakeout`/`rps_120` 的 `retired` 全部抹回 `active`；恢复后注册表状态与 `factor_lifecycle_log` 最新记录重新对齐（`pinned` 位未被波及，`main_net_flow_5d` 仍为 True）。

### 验收 6：#15 / #18 当日 0 条榜单归因（票面假设排除，真因各有各的）

基准 2026-10-30，宇宙 5,575（`股票池`）/ 当日有 bar 5,569；meta 长表 1,028,120 行、198 个截面日；当日截面 `meta[roe]` 非空 4,955、**`meta[debt_ratio]` 非空 0**、`circ_mv` 5,569、`industry` 5,215。产物：`logs/funnel51.log`、`logs/funnel51b.log`、`logs/thresh51.log`。

**#15 `价值低估值v1`（v3）**：5,569 → 硬过滤后候选 **0**。首次失败原因分布 `{roe: 3836, mktcap: 1024, debt_ratio: 449, limit: 138, industry: 100, st: 22}`（合计 5,569）。
- 真因 = `debt_ratio_max=0.7` 落在一个**整列无值**的字段上：`financial_report` 198,635 行中 `total_assets`/`total_liab` 非空 **0 行**（`revenue` 195,093、`net_profit` 198,464、`roe` 193,083 都有），`_financial_meta` 的 `liab/assets` 恒为 NaN，`apply_filters` 把 NaN 判为排除 ⇒ 449 只走到该条的候选全灭（不一致 5 + 6）。
- **估值宽度假设排除**：摘掉 `debt_ratio_max` 后候选 449 只，其中打分项有值 `pe_ttm` 90 / `pb` 91 / `roe_ttm` 449 —— 就算不看 383 只的上限，也还剩 90 只可排名，不是「因为窄所以出不了榜」。
- ⚠ 同一次反事实运行打印的「去掉 `debt_ratio_max` 后最终榜单 = 0 条」**无效**，不得作为证据：脚本只在 `apply_filters` 上放宽了配置，`ConfigurableStrategy` 仍拿原配置在 `generate_signals` 里重跑严格过滤。上面引用的只有「候选 449」与三个因子的覆盖数。

**#18 `机构抱团v2`**：5,569 → 候选 116（排除 `{mktcap: 2913, roe: 2269, limit: 138, industry: 111, st: 22}`）→ 过 `factor_min` 后 **0**。
- 逐项：`pe_pct_3y` 淘汰 76（其中**无值 71**、低于 0.6 仅 5：0.463/0.526/0.575/0.586/0.045），`turnover_low` 淘汰 40（值域 0.001~0.047，门槛 0.4）。
- 但**这不是厚度问题**：当日全市场 `pe_pct_3y ≥ 0.6` 有 162 只、`turnover_low ≥ 0.4` 有 3,345 只、`roe_stable_8q = 1` 有 58 只，**三者交集 0 只**（两两：3 只 / 18 只）。`turnover_low` 中位数 0.500、min 0.0002、max 1.0 —— 阈值本身可达，是**组合不可达**（不一致 7）。#18 就算跑满 925 天历史也永远 0 条。
- 对照：#15 的三个打分项全市场同时有值 328 只（`pe_ttm` 328 / `pb` 382 / `roe_ttm` 5,014），所以「低估值榜」在有 `debt_ratio` 之后是能出榜的。

结论：**票面那句「宽度 383 只 vs 过滤阈值」不是两个 0 条榜的原因**。#15 = 缺失字段 + 过滤器不失败关闭；#18 = 出厂 `factor_min` 三元组不可满足。宽度上限只影响榜单质量（可排名标的从 5,569 降到 90/328 量级），不影响榜单是否存在。

### 验收 1 复核（未达成，差在宽度侧）

`--min-history-days` 口径下厚度已不是问题：15 个 A+B 因子 925 天分区、零空洞（`pe_pct_3y` 674 天）。按票面「≥ 当日基准 90%」重算，12 个达标，3 个差在宽度：`rps_breakout` 89.9%（5,006/5,568）、`pe_ttm` 86.4%（331/383，10-29）、`pe_pct_3y` 81.5%（312/383）。后两者的分母是 `daily_valuation` 当日 383 行（10-29/10-30 均实测 383），属票 04/08 的抓取上限，本票无代码可解。

### 验收 5：锚点回测复验（未过 0.95，厚度假设排除，归因另开票 55）

新增可复现入口 `scripts/run_anchor_backtest.py`（退出码 0=达标 / 1=跑通未达标 / 2=数据不足），同一区间 `--start 2025-02-03 --end 2026-10-30` 实测：

| 指标 | 2026-11-03（重算后） | 2026-10-31（票 32 基线） |
|---|---|---|
| 相关性 | **0.931334024495991** | 0.931334024495991 |
| 调仓 / 成交 / 阻塞 | 21 次 / 6,323 笔 / 15 笔（0.24%） | 21 次 / 6,338 笔含 15 笔阻塞 |
| 行情覆盖 | 5,583 只、基准 423 个交易日 | 339 只补齐时的 142,394 行锚点窗口 |
| 分项嫌疑 | 数据 0.00、复权 1.00（主嫌疑）、撮合 0.21 | 同 |

结论两条：
1. **相关性逐位不变 ⇒ 厚度不是锚点缺口的原因**。锚点链路只读 `bars + members + benchmark`，不读因子值；日线宇宙从 339 只扩到 5,583 只、A/B 因子厚度从 280 天补到 925 天，都没有移动这个数。诊断里「数据 0.00」（持仓缺失价占比 0.02%）与此一致。
2. 主嫌疑是启发式给出的「成分与基准日收益中位相关性仅 0.40 ⇒ 疑似复权口径不一致」，但组合是**等权**、基准是**市值加权**，0.93 量级很可能是权重口径差而不是数据错误；`AnchorConfig` 目前只有等权一种跑法（`index_members` 的 `weight` 字段没被用），无法证伪。**按票面要求另开票 55 做归因**，本票不把「厚度过薄」记为已验证原因。产物：`logs/anchor_real_2026-11-03.log`、`data/reports/anchor_real_2026-10-30.json`（本次重跑覆盖了票 32 的同名产物，数值与票 32 记录完全一致，故证据未丢失）。

### 验收 5 归因结论（2026-11-04，票 55 收敛）

票 55 用「等权 vs 成分权重」双跑 + baostock 官方前复权序列独立对照，把上面那条「复权 1.00（主嫌疑）」**证伪为启发式误报**，同时证实了一个与锚点缺口无关的真缺陷：

| 权重口径 | 相关性 | gate 0.95 | 分项嫌疑 数据/复权/撮合 |
|---|---|---|---|
| `equal`（本票两次实测的口径） | 0.9312867021455342 | ✗ 未过 | 0.00 / **0.00** / 0.21 |
| `snapshot`（流通市值代理权重） | **0.9661328110155781** | ✓ 通过 | 0.00 / 0.00 / 1.00 |

1. **0.9313 的缺口是判据口径问题**：等权组合对标市值加权指数，本来就该差一个风格因子；换成成分权重后 +0.0348，跨过 0.95 线。阈值没有放宽，改的是口径——但 0.9661 用的是市值代理（`index_members.weight` 22 期全 NULL，baostock 成分接口不返回权重），因此不能宣布达标，票 19 的判据按票 55 建议改为「同口径官方权重为主 + 等权为第二判据」。
2. **「复权 1.00」是假阳性**：那条启发式读到的 0.40 就是沪深300成分股与指数日收益相关性的正常水平——实测 338 只成分中位 **0.3952**、p95 0.6041、max 0.6862，**低于 0.70 的占比 100%**。任何一份正确的沪深300成分数据都会把复权项打满，判别力为零；`quant/backtest/anchor.py` 已把 `median_symbol_benchmark_corr` 从 `adjust_score` 移出，只留 notes/metrics。
3. **厚度与覆盖依旧排除**（本票验收 5 的原结论成立，且被再确认一次）：事件回补后相关性只动 −4.7e-5，日线宇宙 5,583 只、缺失价占比 0.02%。
4. **真缺陷另有其物**：baostock 分红表在 2026-09/10 尚未披露它自家前复权序列已生效的期中分红，而 `ingest_events.py --source auto` 是单源选择、`ON CONFLICT DO UPDATE` 让后写源覆盖，事件表实质只有 baostock ⇒ 32 只成分里 7 只 qfq 日收益不一致（最差单日 1.9891%）。回补 5,778 条 akshare 事件后降到 1 只。**它与锚点缺口无关**（只动了 4.7e-5），修复转票 58。

对本票的记录含义：本票验收 5 只需回答「厚度回补后锚点是否越过 0.95」——答案是等权口径下未过，且**未过的原因与本票无关**，不构成本票的厚度/宽度缺陷证据。

### 本票触发的后续票

| 票 | 起因 |
|---|---|
| 52 资产负债表落库 + 硬过滤整列缺失失败关闭 | 不一致 5/6（#15 死榜的直接原因） |
| 53 出厂配置阈值可满足性体检 | 不一致 7（#18 阈值三元组全市场交集 0） |
| 54 量价因子停牌日伪值 | 不一致 3（`rolling min_periods`） |
| 55 锚点相关性归因 | 验收 5（0.9313 未过，等权 vs 加权口径待证伪）→ **已收敛：口径为主因，复权嫌疑是启发式假阳性，见上「验收 5 归因结论」** |
| └ 58 除权除息事件双源合并与新鲜度门禁 | 票 55 的独立复权对照查出 baostock 分红表滞后 + 事件抓取单源（本票不直接触发，经 55 转） |
