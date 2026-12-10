# 81: 退出/仓位/仲裁升级（手册 §35）

**What to build:** 分批升级执行层：
1. **退出规则**：`ExitRules` 增加 `atr_stop`（入场价 − k×ATR14）、`structure_stop`（入场前 N 日摆动低点/前阳线低点取低）、`trailing_take_profit`（浮盈 ≥1R 后将止损上移至成本，或按 ATR 跟踪）；默认值保持向后兼容。
2. **d_max 准入**：ATR% 超过阈值只做准入过滤，不改变仓位。
3. **事件留痕**：回测输出 `rolled_over`/`suppressed`/`data_gap` 事件表；多策略同日同标的按 score/优先级取一，其余记 `suppressed`。
4. **黄金样例**：手册 §20.1 S01 算例（18.28 / 1.72 / 2000 股）作为断言，或明确说明为何权重模型下不适用。
5. **滑点三档报告**：低/中/高三档滑点下的绩效对比。
单笔风险反算股数（`risk_per_trade`）作为独立实验项：先输出"若按手册口径会买多少股"的对照报告，不进入默认回测。

**Blocked by:** 78, 79, 80

**Status:** done

- [x] 新退出规则有单测，旧配置回测结果不变（回归）
- [x] 仲裁事件表可查询，`suppressed` 有原因字段
- [x] 黄金样例或权重模型不适用说明二选一，写入报告
- [x] 三档滑点报告可生成
- [x] `ruff check` 通过

**执行备注：**

- **退出规则扩展**：`stop_loss_mode` 新增 `atr`、`structure`；新增字段 `atr_stop_mult`（默认 2.0）、
  `atr_window`（14）、`structure_lookback`（20）、`structure_stop_beta`（0.4）、
  `trailing_take_profit`（none/breakeven/atr）、`trailing_atr_mult`（2.0）、`d_max`（默认 None）。
  旧配置全部取默认值，`pct`/`candle_low`/`donchian_10` 分支未改；`test_exit_rules.py`、
  `test_paper_portfolio.py`、`test_ticket21.py` 旧断言原样通过（数值结果不变）。
  注意：`exit_rules` 序列化会多出上述默认字段，历史配置的 `config_hash` 会变化（口径变更留痕），
  但回测成交/净值未变。
- **structure 止损**：取「前 `structure_lookback` 日摆动低点」与「前 `stop_lookback` 日内最近阳线低点」
  的较低者，再减 `structure_stop_beta × ATR(atr_window)`；结构低点高于买价或数据不足时回退
  `stop_loss` 百分比。ATR 只用买入日之前已完成的 bar，无未来函数。
- **atr 止损**：入场价 − `atr_stop_mult × ATR`；数据不足时回退 `stop_loss` 百分比。
- **跟踪止盈**：`breakeven` 在入场后最高价达到 1R 时把止损上移至成本；`atr` 为吊灯止损
  `max(入场后最高价) − m×ATR`。均只上移不下移，收盘后更新、次日生效（ATR 需要 14 根 bar 预热）。
- **d_max 准入**：只对买入信号做过滤，`ATR% = ATR(atr_window)/参考价 > d_max` 时跳过并记
  `suppressed: d_max`，不改变目标仓位或下单数量。
- **事件表**：`StrategyBacktestResult.events` / `to_dict()["events"]` 输出
  `{trade_date, symbol, event, reason, detail}`，`event_counts` 按 `event:reason` 汇总：
  - `rolled_over`（`unfilled_exit`）：退出卖单因跌停/停牌未成交，顺延下一交易日；
  - `suppressed`（`d_max`）：准入过滤；
  - `data_gap`（`missing_bar`）：退出检查当日缺 bar。
  同一天同一标的同类型同原因只记一条。
- **多策略仲裁**：`quant/strategy/arbitration.py` 提供 `CandidateSignal` / `arbitrate_signals`。
  同日同标的按 `score` 降序 → `priority` 降序 → `requested_risk` 升序取第一条（排序键不可颠倒），
  其余记 `suppressed: duplicate_signal` 并带 `winner`；可选 `risk_budget` 超出时记
  `suppressed: risk_budget`。仲裁暂不进入单策略回测主循环，供多策略组合编排（票 83）调用。
- **黄金样例**：`quant/strategy/sizing.py` 断言 S01：结构止损 `18.60 − 0.4×0.80 = 18.28`、
  每股风险 1.72；200,000 权益、2% 风险 → 2325 股，20% 单股上限 → 2000 股（40,000 元、1.72% 风险）；
  反例止损 19.40 → 6666 股 = 66.6% 仓位，说明必须叠加单股上限/d_max。默认回测仍是
  `fixed_weight`，该反算仅作对照实验，不进入默认回测。
- **滑点三档**：`quant/strategy/slippage.py` 的 `build_slippage_report` 以 5/10/20bps 三档重跑并输出
  `final_nav/total_return/max_drawdown/sharpe_ratio/n_trades`；测试用真实回测底座验证可生成。
- 测试：`tests/test_ticket81.py` 16 项（配置校验、旧 pct 回归、ATR/结构止损、breakeven/ATR 跟踪、
  d_max、data_gap、rolled_over、仲裁排序/预算、黄金样例、滑点三档）；`ruff check` 通过。
