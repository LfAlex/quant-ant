# 78: A 层趋势回踩策略（S19/S21/S24/S25/S28）

**What to build:** 5 个事件信号因子 + 5 个 `StrategyConfig` 出厂配置 + 回测样例：
`s19_pullback_signal`、`s21_retest_confirm`、`s24_yearline_break`、`s25_shrink_pullback`、`s28_ma_expansion`。
条件与退出按 `doc/design/战法手册落地设计.md` 第四节第一批表格；退出暂用现有 `pct`/`candle_low` + `take_profit_r` + `max_holding_days`，
仓位模型标注 `sizing_model: fixed_weight`。信号因子输出 0/1（条件全满足）或满足度分（S19 用评分，阈值 0.75 由 `factor_min` 门控）。

**Blocked by:** 73

**Status:** done

- [x] 5 信号因子注册可算，条件组合逐项有测试（正例/反例/数据不足）
- [x] 5 个出厂配置可被 `load_strategy_config` 校验通过并跑通回测
- [x] 回测报告含 `rule_version`/`data_missing_flags`/`fill_feasibility`/`sizing_model`（`rule_version` 取配置 hash，`sizing_model=fixed_weight`）
- [x] `s24` 年线向上与 `s28` 张开度突变在真实面板非空（300 只 × 2023-06 起：s24 1175 次、s28 106 次）
- [x] `ruff check` 通过

**执行备注：** 复用手册口径 `kv_prev5`（前 5 日均量不含当日）；`s28` 的 MA20−1ATR 止损在票 81 前先用 MA20 百分比近似，报告标注。v1 实际取 `stop_loss=0.07` 的 pct 止损，`s19` 用 `candle_low`，其余均为 pct + R 止盈。
