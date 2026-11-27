# 53: 出厂配置阈值可满足性体检

**What to build:** 配置校验（票 18 的 `validate`）新增「阈值可满足性」检查：拿当日（或指定交易日）落盘因子值 + meta 列，实测算一遍「硬过滤 + `factor_min`/`factor_max` 之后还剩几只」，为 0 时**拒绝激活**并给出逐项淘汰明细；同时对已有出厂配置跑一次体检，把不可满足的阈值改到可达区间并留版本痕迹。

**Blocked by:** 18 配置化策略；31 因子 bootstrap；51 厚度/宽度审计（实测证据来源）

**Status:** done（体检模块 + 四条激活/安装路径门禁 + 24 条测试已落地并实测；出厂配置逐个给出口径，`机构抱团` 改阈值另存 v3 并激活；2026-10-30 重跑发布落库 173 条，7 个 active 策略全部 >0。`validate` 未内嵌体检，原因见验收条件第 1 条；`趋势跌停反包`/`涨停洗盘` 仍卡在面板宽度，见「遗留」）

## 为什么会漏（票 51 实测，2026-10-30 全市场口径）

#18 `机构抱团v2` 当日 0 条榜单。漏斗：5,569 → 硬过滤后候选 116 → 过 `factor_min` 后 **0**（`pe_pct_3y` 淘汰 76：无值 71 + 低于 0.6 仅 5；`turnover_low` 淘汰 40，值域 0.001~0.047）。

关键：**这不是数据厚不厚的问题**。同一天全市场单独看每个阈值都满足得了：

| 条件 | 全市场满足数 |
|---|---|
| `pe_pct_3y ≥ 0.6` | 162 |
| `turnover_low ≥ 0.4` | 3,345 |
| `roe_stable_8q = 1` | 58 |
| **三者交集** | **0**（两两：`pe_pct_3y∩turnover_low` 3、`pe_pct_3y∩roe_stable_8q` 18） |

`turnover_low` 当日分布 min 0.0002 / 中位 0.500 / max 1.0，所以「≥0.4」本身可达；三个条件同时成立没有任何标的。这配置即使数据齐到 925 天也永远出不了榜——而现在没有任何一层会报错：`validate` 只校验字段类型/取值范围，新鲜度只问「当日有没有跑过」，publish 记 0 条。

顺带：`pe_pct_3y` 有值 308 只 ∩ #18 候选 116 只 = 45 只——先被 `mktcap≥50 亿 / roe≥0.15` 筛剩 116，再撞上估值分位数面板的宽度上限，是双重收窄。

## 验收条件

- [x] **可满足性入口**：`assess_threshold_feasibility`（`quant/strategy/feasibility.py:399`）是纯函数——喂「当日 meta 截面 + 各约束因子的当日值 Series」，产出 `FeasibilityReport`（`feasibility.py:80`）：`universe / candidates / final / market_intersection / constraints[] / excluded 直方图 / pairwise / reasons / window`。每个约束的明细是 `ConstraintCheck`（`feasibility.py:47`）：全市场有值数、全市场满足数、候选内有值数、候选内满足数、`judgeable`。数据侧适配在 `quant/pipeline/feasibility.py`：`FeasibilityChecker`（`74`）负责从落盘因子面板 + DB 截面取数，`check_threshold_feasibility`（`152`）是对外入口（票面建议的函数名与签名一致），拿不到截面时返回 `not_measured`（`139`）而不是猜。
  **与票面的偏差**：票面写的是「`validate_strategy_config`（`quant/strategy/config.py:341`，实际在 `334`）新增可满足性入口」。该函数签名是 `(data, known_factors) -> list[str]`，拿不到 `conn`/因子面板，把体检塞进去要么给它加数据库依赖（污染「纯 schema 校验」这层，API 保存草稿也会跟着打库），要么偷偷建连接。故体检落在**激活/安装动作**上做门禁（下面一条），`validate` 保持纯字段校验；票面真正的判据「不允许激活了但永远空榜」由门禁兑现，未打折。
- [x] **激活门禁**：`require_feasible`（`feasibility.py:279-294`）只对 `infeasible` 抛 `ThresholdInfeasible`（`feasibility.py:155`），不可判定/数据缺失一律**放行并留痕**——把「缺数据」当成「配置无效」是否决掉可用配置的反向错误。四个写入路径都挂上：
  - 出厂安装 `install_factory_configs(..., feasibility=..., trade_date=...)`（`quant/strategy/factory.py:290-306`）：`status="active"` 才体检，任一配置不可满足 ⇒ 抛错且**一个都不写**（不是写到一半失败）；`draft` 安装不受门禁（`tests/test_ticket53.py:test_draft_install_is_not_gated`）。
  - CLI `scripts/install_strategies.py:41-59`：捕获 `ThresholdInfeasible` ⇒ 打印明细 + 非零退出，并提示「改到可达区间后用 `scripts/check_config_feasibility --sweep` 验证，再另存新版本」。
  - 改状态 `set_strategy_status(..., feasibility=..., trade_date=...)`（`quant/strategy/store.py:198-226`）。
  - API `quant/api/repository.py`：`_feasibility_gate`（`219-221`）在 `POST /strategies`（`277-278`）与状态切换（`305-308`，仅 `target_status == "active"`）两处调用；`ThresholdInfeasible` ⇒ **400** 并把逐配置报告透出。
- [x] **三种 0 可分辨**：`verdict` 五值常量（`feasibility.py:29-33`）——`ok` / `threshold_infeasible` / `market_state` / `data_unavailable` / `not_measured`。
  - `data_unavailable`：某条约束整列无值或样本薄到不足以判定（票 52 的 `filter_unavailable` 同源）。
  - `threshold_infeasible`：全市场交集为 0 且回看窗也证明是常态。
  - `market_state`：当日 0 但窗内**常态**能出榜 ⇒ 形态未出现，允许空榜。
  - `not_measured`：截面/面板根本拿不到，未测量**不等于**通过，体检脚本为此单独非零退出。
- [x] **出厂配置逐个体检并落文档**：见下方「体检实测」。
- [x] **改完复跑信号**：见下方「复跑落库」。
- [x] **测试**：`tests/test_ticket53.py` 24 条，覆盖票面四断言——不可满足 ⇒ 拒绝激活（`test_set_strategy_status_refuses_activation_of_infeasible_config`、`test_install_factory_configs_refuses_to_write_when_infeasible`）；可满足 ⇒ 通过（`test_feasible_combination_passes_and_counts_pool`、`test_install_factory_configs_passes_when_feasible`）；数据缺失归到票 52 分支而非「配置无效」（`test_all_nan_factor_column_is_data_unavailable_not_config_error`、`test_thin_market_coverage_is_data_unavailable_not_infeasible`、`test_missing_cross_section_is_not_measured`）；改阈值另存的新版本继承血缘（`test_revised_threshold_saves_as_new_version_with_derived_from`）。

## 实现过程中收紧的两条判据（含自我更正）

1. **全市场覆盖率下限 1%**（`MIN_MARKET_COVERAGE = 0.01`，`feasibility.py:43`；`coverage_floor()` `306-308` = `ceil(宇宙 × 1%)`，最小 1）。14:04 那次体检把 `趋势跌停反包` 判成 `threshold_infeasible`，理由是「全市场交集 0」——但当时它 `limit_down_reversal` **只有 7/5569 只有值**，7 只里凑不出交集不能说明「写死」，只能说明面板太薄（票 51 的结构性上限）。加下限后同一配置改判 `data_unavailable`（`logs/feasibility_after56.json`），退出码从 1 变 2（「存在未测量/不可判定：不能算体检通过，先补数据」）。
2. **回看窗救回要有比例门槛**（`MIN_WINDOW_DAYS = 10`、`MIN_HIT_RATIO = 0.1`，`refine_with_window` `feasibility.py:231-276`，门槛 `required = max(2, ceil(可测天数 × 0.1))`）。14:26 那次（`logs/factory_feas53b.log`）我据「窗内出现过能出榜的天」把 `机构抱团` 从 `threshold_infeasible` 降级为 `market_state`——**该结论作废**：它窗内 60 天只有 1 天能出榜（`required = 6`），偶发一日凑出 1 只的配置做不了每日榜单。收紧后 14:41 复跑（`logs/feas53_pool2.log`）回到 `threshold_infeasible`，并在 reason 里同时给出「窗内 1 天能出榜（<6 天，全市场可满足 49 天）」；`趋势跌停反包` 的 26/60 天则确实 ≥6 ⇒ 保持 `market_state`。窗太短（<10 天）判 `data_unavailable`（`test_window_too_short_is_unjudgeable_not_pass`）。
   窗内统计还有个坑：阈值全部无值的那天等于「没做过滤」，`final` 会等于候选池大小，不能算「能出榜」——`measure_window` 用 `applied`（`feasibility.py:220`）排除这类天，对应 `test_days_without_any_factor_value_do_not_count_as_list`。

## 体检实测（基准日 2026-10-30，真实数据）

`python -m scripts.check_config_feasibility`（默认口径=库里同名最新 active；`--factory` 换成源码里的出厂配置，`--name` 只看一个，`--sweep` 把阈值摊成分位数组合实测哪种能让候选 >0，`--json` 落盘。退出码：0 全通过 / 1 存在 `threshold_infeasible` / 2 存在未测量，`scripts/check_config_feasibility.py:107-118`）。

| 配置 | 14:04（票 56 修复前） | 20:31（票 56 修复后，`logs/feasibility_after56.*`） |
|---|---|---|
| 多因子综合v1 | ok（候选 4291） | ok：宇宙 5572 → 候选 4292 → 阈值后 4292 |
| 价值低估值v1 | ok（候选 382） | ok：382 → 382 |
| 动量反转v1 | ok | ok：4292 → 4292 |
| 龙头战法 | ok | ok：4374 → 4374 |
| **机构抱团** | **threshold_infeasible**：116 → 阈值后 **0**；`roe_stable_8q≥1` 全市场 58、`pe_pct_3y≥0.6` 162、`turnover_low≥0.4` 3343，两两交集 18/30/**3**，三者交集 **0**；窗 60 天仅 1 天能出榜 | **ok**：116 → 阈值后 **18**（v3 去掉 `pe_pct_3y` 硬约束后剩两条，全市场交集 47） |
| 涨停洗盘 | ok（阈值后 1） | ok：4374 → 阈值后 **1**（`limit_shakeout` 全市场有值 336、满足 1） |
| **趋势跌停反包** | **threshold_infeasible**（`limit_down_reversal` 全市场有值 7/5569、满足 0） | **data_unavailable**：有值 7/5572 低于判定所需 56 只（<1%）⇒ 只报「面板太薄」，不否决配置 |
| RPS 动量突破 | ok（阈值后 89） | ok：4380 → 阈值后 89 |

汇总：修复前 `{ok: 6, threshold_infeasible: 2}` 退出码 1（`logs/factory_feas53.log`）；修复后 `{ok: 7, data_unavailable: 1}` 退出码 2（`logs/feasibility_after56.json`）。**没有一次体检能报「全绿」**——这正是本票要的：`data_unavailable` 不允许被当成通过。

## 改阈值的方式与偏差

票面建议「例如 `pe_pct_3y≥0.5`、`turnover_low≥0.1`」。**实际做法不同**：把 `pe_pct_3y` 从 `factor_min` **整体摘掉**（它仍是打分项），`turnover_low` 保持 `≥0.4` 不动。依据是实测证据本身：`pe_pct_3y` 面板宽度被结构性封顶（全市场仅 308/5569 有值，票 51），把它当硬约束等于把榜单上限钉死在几百只里再与 `roe_stable_8q`（58 只）求交；而 `turnover_low≥0.4` 单独满足 3343 只，从来不是瓶颈。`quant/strategy/factory.py:177` 就地写了这条决策注释。

落库版本痕迹（`strategy_config`，未改历史版本）：

| 配置 | 版本链 | 状态 |
|---|---|---|
| 机构抱团 | v1 `#10` → v2 `#18`（`pe_pct_3y≥0.6 + turnover_low≥0.4 + roe_stable_8q≥1`）→ **v3 `#25`**（去掉 `pe_pct_3y` 硬约束，`lineage.derived_from = 18`，`data_snapshot_date = 2026-10-30`，2026-11-03 15:53 写入） | v1/v2 `draft`，v3 `active` |
| 趋势跌停反包 | v1 `#12` → v2 `#20` → v3 `#22` → v4 `#23` | v3 `retired`，v4 `draft`（未激活：本票判它 `data_unavailable`，缺的是数据不是阈值） |
| 涨停洗盘 | v1 `#11` → v2 `#19` → v3 `#24` | `draft`（当日只 1 只，够不上激活） |

## 复跑落库

主链路 run 5（`2026-11-03 15:57:24 → 16:32:24`，`degraded`）的 publish 步骤实测：`#2 M3演示策略 30｜#14 多因子综合v1 30｜#15 价值低估值v1 30｜#16 动量反转v1 30｜#17 龙头战法 15｜#21 RPS 动量突破 20｜#25 机构抱团 8` ⇒ **7 个 active 配置全部 >0，合计 163 条**，`signals` 步骤同为 163、`failures {}`。**票面「每个启用策略当日榜单条数 > 0」由这次满足**，无需要求「为何应为 0」的例外。

两点必须写清：① run 5 里 `机构抱团 8` 是在**票 56 换手率口径修复之前**算出来的（`turnover_low` 被污染 ⇒ 候选收窄），修复后的只读复算给 18；② `#14` 落库行数是 31 而非 30——多的一行是票 57 的幽灵行（库里 `sum(weight)=1.033323`），与本票无关，已在票 57 清账为 30。原快照存 `logs/pipeline_run_1030_before57.json`。

**票 57 落地后的重跑发布**（2026-11-03 21:22:57 → 21:46:14，`pipeline_run` 状态 **done**，`--skip-hit-tracking`）：`signals 173 条 / 7 个策略 / failures {}`，publish 明细 `机构抱团 18｜龙头战法 15｜M3演示策略 30｜动量反转v1 30｜RPS 动量突破 20｜价值低估值v1 30｜多因子综合v1 30` ⇒ **173 条**，库里 `count(*)` 逐配置核对一致（#2 30｜#14 30｜#15 30｜#16 30｜#17 15｜#21 20｜#25 18）。

这兑现了本票与票 56 之间欠下的那一步：`机构抱团` 从 run 5 的 8 条变成 **18 条**，与票 53 体检在修复后数据上的只读复算（`logs/feasibility_after56.json`：候选 116 → 阈值后 18）**逐位对上**，也与票 56 的漏斗复算合计 173 一致。`sum(weight)` 实测：#2/#14/#15/#16 `0.999990`、#17 `1.000005`、#21 `1.000000`、#25 `1.000008`——`≠1` 都是 6 位小数逐行舍入的累加，不是权重缺陷（票 57 已论证）。复检全部干净：`scripts/audit_signal_ghosts` 退出码 0、`scripts/check_freshness --date 2026-10-30` `status ok`（存证 `logs/after57_republish_checks.txt`）。

`#24 涨停洗盘`（draft）库里仍是票 35 时写的 1 行，未被本次发布触碰——它的体检结论是「当日只 1 只够不上激活」，保持 draft 是正确状态，不是遗漏。

## 范围边界

不引入优化器自动调参（票 40 是组合权重，不是准入阈值）；改动仅限出厂配置与本票新增校验，不动因子定义。

## 遗留（不在本票关闭）

1. `趋势跌停反包` 卡在 `data_unavailable`：缺的是 `limit_down_reversal` 面板宽度（全市场仅 7/5572 有值），属票 51/票 54 的数据侧工作；补齐后本票体检才会从退出码 2 变 0。**在此之前不允许把它记成「体检通过」。**
2. `涨停洗盘` 全市场只 1 只满足 `limit_shakeout>=1`（有值 336/5572）——同样是宽度问题，激活与否的决策留待厚度补齐后重评。
3. 门禁只覆盖「阈值交集是否为空」这一种配置写死，不评估「阈值合起来还剩几只」的统计显著性：`涨停洗盘` 当日 1 只是 `ok`，但 1 只的每日榜单是否还有配置意义，属产品判断，需要单独论证。
4. `--sweep` 的分位数扫描只在单测里跑过（`test_sweep_surfaces_reachable_combinations`），**没在真实数据上跑过**：本票改阈值用的是体检明细里的逐项满足数直接推断，不是 sweep 输出。需要扫参时按 `--name 机构抱团 --sweep` 执行。
