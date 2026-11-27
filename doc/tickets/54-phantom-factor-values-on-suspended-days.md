# 54: 量价因子停牌日伪值（rolling min_periods）

**What to build:** 让「当日没有行情却算出因子值」不再发生：量价类滚动因子在标的当日无 bar 时必须产出 NaN（而不是拿停牌前的窗口均值冒充今日值），并把这条判据变成可验收的体检项——逐因子报告「有值但当日无 bar」的标的数与占比。

**Blocked by:** 11 预处理流水线；12 技术因子；51 厚度/宽度审计（实测证据来源）

**Status:** done（2026-11-03 验收，见文末「验收记录」）

## 为什么会漏（票 51 实测，2025-09-01）

`turnover_low` 等因子用 `rolling(20, min_periods=5).mean()`：当日 NaN 只要窗口内有 5 个有效值就出值。实测当日有 bar 的 5,122 只里，`turnover_low` 有值 5,129 只，其中 **7 只当日无 bar**（`002516.SZ 002633.SZ 301040.SZ 603213.SH 603359.SH 688110.SH 688478.SH`）——0.14% 的截面值是停牌前的均值冒充今日。

危害不是直接污染净值（撮合端无 bar 不会成交），而是：①占用 top-N 名额，把真实可买的标的挤出去；②截面分位/中性化里混进幽灵样本，分位失真；③榜单上出现「今天根本买不到」的标的，破坏票 35 的成交可行性标注语义。

对照组：基本面类同样有「有值但当日无 bar」（`profit_yoy` 5,016 只里 105 只），但那是 PIT 面板的正常 carry-forward（财报未按日更新），**语义可接受**；量价类不可接受。所以判据必须按类别分开，不能一刀切。

## 验收条件

- [x] 新增体检函数（形如 `quant/factor/diagnostics.py:phantom_values(data_dir, trade_date, *, category) -> dict`，与票 14 的 RankIC 诊断同模块）：逐因子统计「因子有值 ∩ 当日无 bar」的标的数与占比，按 `category` 分组；量价（tech）类为缺陷，基本面（fundamental）类只报告。
- [x] 出厂量价因子全部整改：当日无 bar ⇒ 该标的当日为 NaN。整改方式须写明是「按 bar 存在性掩码」还是 `min_periods=window`，并说明为什么（后者会砍掉上市初期样本，实测须给出损失的标的数）。
- [x] 整改后复跑体检：tech 类幽灵值占比 = 0；同时复跑受影响因子的 RankIC/覆盖宽度（票 14 诊断），确认不是靠「少算」把问题藏起来——宽度下降须逐因子列出并解释。
- [x] 受影响策略复跑信号（`turnover_low`/`volume_ratio_5`/`ma_cross`/`rsi_14`/`momentum_20` 等被引用的），榜单条数变化写进本票；若某策略榜单因此变空，按票 53 的三分类归因，不得留白。
- [x] 体检进新鲜度：tech 类幽灵值 > 0 当日告警（与票 33 的新鲜度框架合并，不新建告警通道）。
- [x] 测试：构造「停牌 10 日后仍落在 rolling 窗口内」的样例，断言整改前出值、整改后为 NaN；基本面类样例断言仍出值（防止把 PIT 语义改坏）；`min_periods` 与掩码两种方式各有一条黄金值用例。

## 范围边界

不改基本面因子的 carry-forward；不动撮合端（无 bar 不成交已验证）；不引入「停牌前 N 日插值」这类补值——那是另一类决策，需要单独论证。

## 验收记录（2026-11-03）

### 1. 体检函数

`quant/factor/diagnostics.py`：

```python
phantom_values(data_dir, trade_date, *, categories, factor_names=None,
               bars=None, sample_limit=8) -> PhantomAudit
PhantomAudit(trade_date, bars, rows)   # .defects / .reported / .by_category() / .describe() / .to_dict()
PhantomRow(factor, category, valued, phantom, ratio, sample, defect)
symbols_with_bars(data_dir, trade_date) -> int
```

配套 CLI `scripts/audit_factor_phantoms.py`：`--date`（可多日）／`--range START END`／`--names`／`--json PATH`／`--cost`／`--report-only`；退出码 `0` 干净、`1` 有量价类缺陷、`2` 当日无日线分区（**无法判定，不等于通过**）。

与票面的三处口径差异（都记在此处，不藏在代码注释里）：

- 票面写 `-> dict`，实交付 frozen dataclass + `to_dict()`——和票 14 其它诊断同一个形状，字段可比、可 JSON 导出。
- 票面形参 `category`，实为 `categories: Mapping[str, str]`（因子名→类别）**由调用方传入**：诊断模块不碰 PG，才能纯离线单测；PG 查询落在新鲜度侧新增的 `quant/pipeline/freshness.py:_active_factor_categories`。
- 票面用 `fundamental` 一词，注册表里存的是 `fund`（实测类别只有 `tech/alt/fund/capital`）。判据按 `category == "tech"` 判缺陷、其余只报告，语义与票面一致，字面不同。

### 2. 整改方式：按 bar 存在性掩码（不是 `min_periods=window`）

引擎收口，一处生效全站（`quant/factor/engine.py`）：

```python
raw = self.compute(factor_name, data)
if spec.category == CATEGORY_TECH:
    raw = mask_missing_bar(raw, bar_reference(data))  # 预处理之前
```

`bar_reference` 用 `raw_close`（只喂复权价的调用方退回 `qfq_close`）判「当日有没有 bar」——不复权收盘价就是原始日线行本身，存在性口径与 bar 完全一致。掩码放在 winsorize／zscore／中性化／截面分位**之前**，所以幽灵样本连截面统计都不进（`test_ghost_never_enters_cross_sectional_preprocess_stats` 拿「宇宙里根本没有这个幽灵」做对照，逐格相等）。

三处源码级补充，因为缺陷发生在函数内部的截面运算里，事后掩码救不回被污染的分位：

| 文件 | 机制 | 改法 |
| --- | --- | --- |
| `factors/momentum.py`、`factors/rps.py`、`factors/technical_patterns.py` | `pct_change` 默认 `fill_method='pad'`：停牌日被填满，20 日基线缺失时还会往前借价 | `pct_change(window, fill_method=None)` |
| `factors/institution.py:turnover_low` | `rolling(20, min_periods=5).mean()` 拿陈旧窗口均值冒充今日，再进 `rank(axis=1)` 把所有其他标的的分位推偏 | `averaged = averaged.where(panel.notna())`，**在分位之前** |
| `factors/rsi.py` | `ewm(min_periods=14)` 跳过 NaN 沿用上一状态 | 源码不动，由引擎掩码置 NaN（它不做内部截面运算） |

为什么不选 `min_periods=window`（`--cost` 实测，2026-10-30，当日有 bar 5,572 只）：全窗口口径要在掩码之外**额外**砍掉这些历史样本——

| factor | 掩码清除 | 全窗口额外误伤 |
| --- | --- | --- |
| momentum_20 | 3 | 384 |
| rps_breakout | 0 | 566 |
| rsi_14 | 3 | 373 |
| turnover_low | 3 | 381 |
| ma_cross | 0 | 383 |
| turnover_5d | 0 | 2 |
| volume_ratio_5 | 0 | 381 |

掩码只砍「今天没有行情的人」，全窗口连「上市不满一个窗口」和「窗口里有一天停牌」的正常样本一起砍——那是用少算来掩盖算错。

### 3. 复跑体检 + RankIC/宽度（不是靠少算藏起来）

**单日**（`logs/phantoms_after54.txt`）：2025-09-01（bar 5,122）、2026-10-30（bar 5,572）7 个 active 量价因子幽灵值全部为 0；票面点名的 7 只整改前都在 `turnover_low` 分区里，整改后 7 只全部消失（已逐只核对）。

**全历史**（2023-01-03~2026-10-30，925 个交易日、12,797 个 因子×日 分区；`logs/phantoms_history_{before,after}54.txt`）：

| factor | 整改前 有幽灵的天数 | 整改前 幽灵行数 | 整改后 |
| --- | --- | --- | --- |
| momentum_20 | 920／925 | 10,851 | 0／0 |
| rsi_14 | 920／925 | 10,851 | 0／0 |
| turnover_low | 877／925 | 5,231 | 0／0 |
| ma_cross／rps_breakout／turnover_5d／volume_ratio_5 | 0 | 0 | 0／0 |

非量价类计数一字未动（`roe_ttm` 320,178、`profit_yoy` 258,029、`roe_stable_8q` 208,342、`pb` 159,890、`pe_ttm` 150,045、`pe_pct_3y` 69,106、`margin_change_5d` 3,779、`emotion_cycle` 4,367、`break_rate` 3,271）——PIT carry-forward 没被碰。

**RankIC 与宽度**（5 日前向收益、spearman、2023~2026 全区间 905 期；`logs/ticket54/ic_before_after.txt`；「整改前」是同一批行情按整改前代码语义重放，见 `/tmp/ticket54_ic.py`）：

| factor | 宽度 前→后 | 变化 | RankIC 前→后 | ICIR 前→后 | IC>0 |
| --- | --- | --- | --- | --- | --- |
| ma_cross | 4,844 → 4,844 | +0 | −0.0563 → −0.0563 | −0.354 → −0.354 | 0.345 |
| momentum_20 | 4,883 → 4,866 | **−17（−0.35%）** | −0.0547 → −0.0546 | −0.449 → −0.449 | 0.304 → 0.303 |
| rps_breakout | 4,615 → 4,615 | +0 | −0.0286 → −0.0286 | −0.444 → −0.443 | 0.292 → 0.294 |
| rsi_14 | 4,888 → 4,877 | **−12（−0.24%）** | −0.0607 → −0.0607 | −0.414 → −0.414 | 0.349 |
| turnover_5d | 4,879 → 4,879 | +0 | −0.0762 → −0.0762 | −0.397 → −0.397 | 0.349 |
| turnover_low | 4,891 → 4,885 | **−6（−0.13%）** | +0.0648 → +0.0648 | 0.323 → 0.323 | 0.622 |
| volume_ratio_5 | 4,842 → 4,842 | +0 | −0.0432 → −0.0432 | −0.437 → −0.437 | 0.339 |

三个有宽度下降的因子，降幅与幽灵数量级一致（momentum_20 全历史 10,851 行／925 天 ≈ 11.7 只/日，加上「窗口基线日无 bar」的重放样本共 17 只/日），RankIC 与 ICIR 在小数第 3~4 位不动——预测力不是靠幽灵撑起来的。另：momentum/ma_cross/rsi 的 RankIC 为负是 A 股短周期反转特征（票 14 早已记录），与本票无关。

**逐格归因**（`logs/ticket54/before_after_diff.txt`、`logs/ticket54/width_attribution.txt`，三个抽验日）：

- `ma_cross`／`turnover_5d`／`volume_ratio_5`：0 删除、0 位移——无缺陷处不误伤（掩码不是「少算」）。
- `momentum_20`：删 10／17／10 只（2024-06-17／2025-09-01／2026-10-30），其中「当日无 bar」10／7／3，其余为**当日有 bar 但 20 日前基线日无 bar**（pad 借来的价，同样不该出值）。
- `rsi_14`：删 10／7／3，全部是真幽灵（`ewm` 沿状态）。
- `turnover_low`：删 1／10／5，其中 1／7／3 是真幽灵，其余当日有 bar 但**换手率当日缺值**（源码掩码按 `turnover_rate` 存在性，比 bar 存在性略严，见遗留）。
- `rps_breakout`：不删格，但 2025-09-01 有 1 只（`002487.SZ`）0→1 翻牌——分位不再被 pad 出来的幽灵顶掉，属预期修正。
- 进 preprocessed 的因子，幸存格子整体位移 ≤0.027（zscore 统计里幽灵出局），无个股被清零。

### 4. 受影响策略复跑

因子先按整改后代码全历史重算落库（`logs/ticket54/recompute.log`：2023/2024/2025/2026 逐年 `exit=0`，血缘写入新 `output_hash`；日志前半的 `exit=1` 是我第一次把 `--start '$y'-01-01` 引号写坏导致参数解析失败，不是数据失败，已改写 `logs/ticket54/recompute_all.sh` 重跑）。

2026-10-30 榜单（`logs/ticket54/boards_{before,after}.json`，按 `strategy_id` 对比）：

| 策略 | 前 | 后 | 变化 |
| --- | --- | --- | --- |
| M3演示策略#2 | 30 | 30 | 成员同，名次顺序变、最大分差 0.0129 |
| 多因子综合v1#14 | 30 | 30 | 榜尾换 1 只：`603901.SH` 掉出、`301606.SZ` 进（0.9579 → 0.9605 的切线交换），最大分差 0.0034 |
| 价值低估值v1#15 | 30 | 30 | 完全一致 |
| 动量反转v1#16 | 30 | 30 | 成员同，顺序变、最大分差 0.0075 |
| 龙头战法#17 | 15 | 15 | 成员与顺序同，最大分差 0.0005 |
| RPS 动量突破#21 | 20 | 20 | 完全一致 |
| 机构抱团#25 | 18 | 18 | 成员与顺序同，最大分差 0.0001 |
| **合计** | **173** | **173** | 条数不变，**无榜单变空** ⇒ 票 53 三分类归因不触发 |

`603901.SH` 当日有 bar（close 10.33），它不是被掩码的对象：掉出是因为幽灵退出截面统计后各标的分数微移，切线两侧互换（榜尾三只 0.9608/0.9597/0.9579 → 0.9625/0.9618/0.9605）。这正是本票要修的「幽灵占用 top-N 名额」的反向印证——名额还给了真实可买的标的。

落库自检：`scripts/audit_signal_ghosts --date 2026-10-30` `exit=0`，两个「一日多写入时刻」的分区（#14、#25）行数与 publish 记录一致，库里没有幽灵行。

### 5. 进新鲜度

`check_factor_phantoms` 作为第 4 项挂进 `check_freshness`（票 33 框架，不新建告警通道），`quant/pipeline/__init__.py` 已导出。真数据：

```
scripts/check_freshness --date 2026-10-30
  phantoms ok=true
  "7 个量价因子当日幽灵值为 0｜当日有 bar 5572 只；非量价类同日计数（只报告，不判缺陷）：
   break_rate[3]、emotion_cycle[3]、margin_change_5d[258]、profit_yoy[3]、roe_stable_8q[3]"
```

失败关闭两条：当日无日线分区 ⇒ `ok=false`「无法判定 bar 存在性（未验证不等于通过）」；体检自身抛异常 ⇒ `ok=false` 并带异常类型。两者都不许当通过。

### 6. 测试（`tests/test_ticket54.py`，20 条）

样例宇宙：40 个交易日、5 个标的，`GHOST` 停牌最后 10 日（仍落在 20 日窗口内）、`NEW` 只上市 12 日。

- 缺陷复现 3 条：`pct_change` 默认 pad 造值／`min_periods=5` 的滚动均值冒充今日／`ewm` 沿上一状态穿越停牌。
- 整改后 NaN 2 条：`momentum_20`（源码级）、`rsi_14`（引擎掩码级，用最小注册表替身走真实 `compute_with_preprocess`）。
- `turnover_low` 掩码在分位之前：幽灵出局后干净分位 `AAA 2/3｜BBB 1/3｜NEW 1.0`，带上幽灵则被推成 `0.625｜0.25`。
- 预处理统计不被污染（与「宇宙里没有幽灵」逐格相等，`iloc[SUSPENDED_FROM:]` 段）。
- 基本面 carry-forward 仍出值（`profit_yoy` 类别 `fund`，停牌日照旧 0.15）——防把 PIT 语义改坏。
- 黄金值两条路径：掩码路径（`test_engine_masks_bar_value_that_the_factor_function_still_produces`）、全窗口路径（满 20 根 ⇒ `ma_cross=0`，19 根 ⇒ NaN，坐实「全窗口会砍上市初期样本」）。
- `rps` 分位不被 pad 幽灵顶掉；体检函数分族判缺陷、无分区跳过；新鲜度 4 条 + `check_freshness` 集成 2 条（告警文本含 `phantoms` 与 `momentum_20`）。

门禁：`ruff check quant/ scripts/ tests/` 全过；`ruff format` 已应用；`pytest tests/test_ticket54.py tests/test_ticket33.py` = 44 passed（20 + 24）。

## 偏差与遗留（如实记录）

1. **验收 4 的执行方式偏差**：票面写「受影响策略复跑信号」，我改走 signals-only（`/tmp/ticket54_signals_only.py`，直接调 `DefaultBackend.signals/publish`，`factor_lookback_days=430`）。完整 `run_pipeline` 的第 1 步会按 6 进程逐标的增量同步全市场日线（2026-10-30 那次 17 分钟仍未走完 ingest，且它只重写 10-23~10-30 已在库的行情），与本票判据无关；因子值与榜单都是整改后代码重算，链路后半段（signals→publish→confirm→delivery）语义未变。**没有**把它当「全链路已跑通」——全链路的真实一次跑通仍记在票 23/票 115。
2. **`turnover_low` 的掩码口径比票面略严**：按 `turnover_rate` 当日存在性掩码，而票面判据是「当日无 bar」。换手率缺值但当日有 bar 的标的（实测 2~3 只/日）也会被置 NaN。理由：该因子的输入就是换手率，输入缺失时窗口均值不是「今日的低换手」；且它不进撮合，只影响排名。
3. **alt 类 `pct_change` pad 未改**（`factors/sector.py`）：票面范围边界写明「不改基本面因子的 carry-forward」，`sector_strength`/`emotion_cycle` 等 alt 类同样有 pad 用法，本轮只按判据「非 tech 只报告」处理。`margin_change_5d` 报告口径 12.19%（ETF 份额混入两融面板）需要单独论证，未开票。
4. **注册表 `version` 未 bump**：`register_factor` 只在 `params`/`preprocess`/`func_name` 变化时递增，本轮改的是函数体与引擎收口，所以 `factor_registry.version` 仍是 v1，血缘 `version` 不变，取证只能靠 `factor_lineage.output_hash`（重算已写入）。复现整改前分区请对照本票的代码 diff，不要指望版本号。
5. `volume_ratio_5` 在票面被列为「须整改」，实测历史 925 天 0 幽灵（`rolling(5)` 默认 `min_periods=5` 且 volume 缺值即 NaN），无缺陷可修；它仍落在掩码覆盖的 tech 类里，将来出缺陷由引擎兜住。
