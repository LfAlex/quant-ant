# 79: A 层突破与区间策略（S20/S34/S38）

**What to build:** 3 个信号因子 + 3 个 `StrategyConfig` + 回测：
- `s20_box_breakout`：箱体成立 + 收盘突破上轨 + `kv>1.5` + 板块非极端退潮；
- `s34_box_reversion`：箱体成立 + 触下轨缩量（低吸）或触上轨放量滞涨（高抛），做多侧只保留低吸；
- `s38_turtle_20_10`：收盘创 20 日新高入场、跌破 10 日新低离场（出场走 `exit_rules`，入场由 `donchian_breakout_20` + `factor_min`）。
依赖票 74 的 `box_state`、`donchian_breakout_20`、`donchian_breakdown_10`。

**Blocked by:** 74

**Status:** done

- [x] 3 信号因子注册可算，箱体成立/突破/假突破三类测试
- [x] S38 出场规则在回测引擎中可表达（`exit_rules` 扩展或专用策略包装，二者择一并写清）
- [x] 3 配置回测跑通，报告字段齐全
- [x] `ruff check` 通过

**执行备注：**

- 出场表达方式选择 **`exit_rules` 扩展**：新增 `stop_loss_mode="donchian_10"` 与 `donchian_window`（默认 10）。
  回测在每日开盘前检查「昨日收盘 < 前 N 日最低价（窗口不含昨日）」，触发则按当日开盘（`T1_open`）卖出，
  `exit_reason="donchian_exit"`（标签「跌破通道新低」）；donchian 模式不要求 pct 止损/止盈 R。
  `S38海龟20_10` 配置直接使用该模式，未引入专用策略包装类。
- `s20_box_breakout` 条件：`box_state=1` + `close > 上轨 + 0.5×ATR_{t-1}` + `kv>1.5` + 布林带宽 `BW_{t-1}<12%` +
  情绪五段状态≠4。「板块非极端退潮」以全市场情绪代理实现（无行业级情绪面板），已在因子描述中注明。
- `s34_box_reversion` 只保留做多低吸端：`low ≤ 下轨 + 0.3×ATR`、`close ≥ 下轨`、`kv<0.8`；上轨高抛侧未做因子。
- `box_state` 重构为复用 `box_levels(...)`，原行为与既有黄金值测试保持不变。
- 真实面板（248 只有数据股票 × 2023-06-01→2026-11-27）非空：`s20` 10 次/10 只（funnel：箱体 1024 → 突破 101 →
  放量 47 → BW 13 → 情绪 10，口径严格非空）；`s34` 48 次/20 只；`s38` 9439 次/242 只。
- 因子总数 76→79；`tests/test_ticket31.py`、`tests/test_ticket21.py` 名单同步。
- 回测报告字段沿用票 78 的 `rule_version`/`sizing_model`/`data_missing_flags`/`fill_feasibility`。
- S20/S34 的箱体边界止盈止损（上轨−0.3ATR / 跌回下轨）先以 pct+R 近似，精确规则待票 81。
