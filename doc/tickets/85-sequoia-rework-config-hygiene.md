# 85: Sequoia 重构保留 + 全库配置卫生

**What to build:** 6 个 Sequoia 配置按“重构保留”落地——合理的组合规模、调仓频率、过滤与退出规则，同区间重跑对照用数据说话；同时给全部配置做一次卫生体检与批量修正。用户已拍板：重构保留，不归档了事。

**Blocked by:** —（无阻塞；对照报告建议在票 84 之后评估，以便用真实胜率口径）

**Status:** done（2026-12-05）
**Triage:** ready-for-agent

## 背景（2026-12-05 数据核验结论）

- Sequoia 配置实况（实际为 6 个，票面原写 5 个）：单因子 + `top_n=500` + daily 调仓 + 无 exit_rules（运行时点早于票 81）→ 换手 560–2495、费用/平均净值最高 296%、总回报 -95%~-99.97%；同一策略 HighTightFlag 改 monthly = +0.09%——摩擦毁灭已证伪，组合规模与频率是病根。
- 全库卫生现状：suspend 过滤 **0/56** 开启、st 仅 9/56、`portfolio.max_weight` 全部未设、部分配置用 `current_bar` 成交时点。
- 工厂已定义 Sequoia 出厂退出规则但未同步进库（同步脚本只覆盖 active 状态）。
- Turtle 的 `circ_mv` 排名是刻意设计（突破池内按流通市值排序），保留并在口径中写明。

## 改动点

1. **Sequoia 重构**：top_n 500→30；rebalance daily→weekly；mktcap 加下限（30–3000 亿）；st/suspend 过滤开启（`FilterConfig` 语义：`False = 排除`）；出厂退出规则同步进库；保留 circ_mv 排名口径并写入配置备注。
2. **重跑对照**：重构版在 2024H1 与 2019–2025 两个区间各跑一次，与旧 daily 版产出对照报告（换手、真实费用拖累、净值、真实胜率）；旧配置版本化保留，不原地覆盖。
3. **同步脚本扩大覆盖**：`apply_factory_exit_rules` 支持 `--status`（默认 active）与 `--name` 名单、`--dry-run` 只输出 diff。
4. **全库体检脚本**：输出全部 `strategy_config` 行的 suspend/st/mktcap/deal/turnover_cap/max_weight 现状与建议值，可重复执行、JSON 落盘。
5. **批量修正**：按风格执行——最新版本 st+suspend 排除；`current_bar` 改 `T1_open`；补市值下限；turnover_cap/max_weight 按风格设上限。退役历史版本默认不动，避免改写旧回测口径。

## 验收

- [x] 重构版 Sequoia 年化换手 <50、年化成本拖累 <5%，对照报告入库
- [x] 体检脚本重复执行输出全量体检表，修正项可追溯（before/after）
- [x] 修正后配置回测可运行，选股信号不含停牌标的（`test_sequoia_filters_out_suspended_symbols`）
- [x] 旧配置版本化保留（新建 524–529 v2，旧 60–65 retired 原样保留）
- [x] `ruff check` 通过

## 实现（2026-12-05）

### 关键语义修正

`FilterConfig` 布尔项语义是 **True = 允许该状态，False = 排除**（`quant/strategy/config.py:74-82`，
`quant/strategy/filters.py:105` 执行 `if not filters.suspend: mark(suspended)`）。
第一轮批量修正误按“True = 过滤”写反，把最新 34 个配置放开 ST/停牌；已全部改回
`st=false / suspend=false`，并将 524–529 的 `universe` 描述同步为
“全A(剔除ST/停牌，保留涨跌停)”。修正记录见 `data/reports/ticket85/config_fix.json`。

### 工厂与入库版本

- `quant/strategy/factory.py` `_sequoia_config`：`top_n=30`、`max_weight=0.10`、
  `turnover_cap=0.5`、`mktcap=[30,3000]`、`st=false`、`suspend=false`、
  `limit=true`（保留涨跌停，事件策略本身需要涨停/跌停语义）；
  退出规则沿用 `_SEQUOIA_EXIT`（candle_low 止损 + 2R 止盈 + 30 日最长持有 + 5 日冷却）。
- 新配置落库为 524–529（v2, active）；旧 60–65 为 retired，原配置与旧回测口径未改。
- 调仓频率是回测运行参数而非配置字段，对照统一用 `rebalance=weekly` 跑新配置，
  旧配置用 `daily`（2019–2025 旧结果沿用 runs 6–11，2024H1 新跑 100/102/104/109/114/118）。

### 对照结果

年化换手 = 区间换手 × 252 / 净值点数；年化费用拖累 = 成交台账 `fee` 汇总 / 平均净值
× 252 / 净值点数（滑点是建模假设，单列不计入门禁）。

2024H1：

| 策略 | 旧 daily 收益 | 旧 年化换手 | 旧 年化费用 | 重构 weekly 收益 | 新 年化换手 | 新 年化费用 |
|---|---|---|---|---|---|---|
| Turtle | -83.6% | 309.2 | 45.9% | -13.8% | 42.9 | 2.3% |
| MaVolume | -81.0% | 419.9 | 32.1% | -22.6% | 44.0 | 2.4% |
| HighTightFlag | -33.2% | 111.0 | 9.2% | -10.8% | 18.2 | 1.0% |
| LimitUpShakeout | -79.2% | 270.8 | 14.8% | +0.9% | 11.3 | 0.6% |
| UptrendLimitDown | -90.5% | 280.8 | 15.7% | -19.0% | 17.8 | 1.0% |
| RpsBreakout | -32.6% | 81.2 | 17.8% | -7.4% | 49.6 | 2.7% |

2019–2025：

| 策略 | 旧 daily 收益 | 旧 年化换手 | 旧 年化费用 | 重构 weekly 收益 | 新 年化换手 | 新 年化费用 |
|---|---|---|---|---|---|---|
| Turtle | -99.1% | 263.6 | 44.0% | -73.8% | 37.3 | 2.6% |
| MaVolume | -99.7% | 370.1 | 39.8% | -57.3% | 42.0 | 2.4% |
| HighTightFlag | -97.1% | 113.1 | 7.2% | -45.3% | 14.1 | 0.8% |
| LimitUpShakeout | -100.0% | 233.4 | 13.3% | -32.3% | 11.0 | 0.6% |
| UptrendLimitDown | -100.0% | 194.4 | 12.1% | -74.2% | 17.0 | 0.9% |
| RpsBreakout | -95.8% | 83.1 | 20.5% | -92.5% | 49.9 | 3.5% |

- 12/12 重构配置满足“年化换手 <50 且年化费用 <5%”；RpsBreakout 贴边（49.6/49.9），
  后续若调参需优先降换手。
- 旧配置月频对照（run 12，HighTightFlag，2019–2025）：收益 +0.09%、换手 38.4（年化约 5.7）
  ——进一步印证频率是主因。
- 对照数据落盘 `data/reports/ticket85/sequoia_comparison.json`，
  由 `scripts/sequoia_rework_report.py` 从 `backtest_run` 结果 JSON 生成。

### 体检与批量修正

- `scripts/audit_strategy_configs.py`：扫描 62 个 `strategy_config` 版本，标记每个
  (name, owner_id) 的最新版；输出现状+建议，落盘 `data/reports/ticket85/config_audit.json`。
  修正后 34 个最新版本 0 建议；28 条建议均属于默认不改的退役历史版本。
- `scripts/fix_strategy_config_hygiene.py`：默认只改最新版，校验 `StrategyConfig` 后落库；
  `--dry-run` 输出 `config_fix_dry_run.json`，实际修正输出 `config_fix.json`（幂等，二次 dry-run = 0）。
- `scripts/apply_factory_exit_rules.py`：支持 `--status`/`--name`/`--dry-run`。
  注意：**不要全量 run**——S 系配置在票 81 后已有更细的 exit 字段，全量同步会覆盖。

### 验证

- `pytest tests/test_sequoia.py tests/test_ticket85_config_hygiene.py tests/test_performance_metrics.py`：33 passed。
- `ruff check`：factory、四个票 85 脚本与两个测试文件全部通过。
- 浏览器（策略配置页）：Sequoia-Turtle v2 详情中 `st/suspend` 开关均为关闭，
  JSON 显示 `top_n=30`、`max_weight=0.1`、`mktcap=[30,3000]`、退出规则已启用。
- 注意：本票开工前置「票 73–83 在途工作已提交」仍未满足（本轮按要求未做 git 提交）。
