# 84: 报告可信度修复——真实胜率、错误留痕、基准落库

**What to build:** 让"这份回测可信"重新成立：报告里的胜率与盈亏比改成真实已实现盈亏口径（不再是恒 0.5 的占位值）；失败的回测能在库里查到原因；报告页能直接看到绝对收益与相对基准的超额，不用去翻 JSON。

**Blocked by:** —（无阻塞，随时可开工。开工前置：票 73–83 在途工作已提交）

**Status:** done（2026-12-05）
**Triage:** ready-for-agent

## 背景（2026-12-05 数据核验结论）

- 现行 `calculate_win_rate` 在存在卖出成交时恒返回 0.5、盈亏比恒返回 1.0（代码注释明写"简化"）。受影响的是 runs 5–17 等旧路径报告——Sequoia 系全部显示假 50% 胜率；runs 48+ 走另一条真实计算路径，两条口径并存本身就误导。
- `backtest_run` 无 error 列：5 个 failed runs（14/15/52/54–57）查不到失败原因，只能翻日志。
- 绩效 metrics 里没有 `benchmark_return`/`active_return`：基准 000300.SH 已参与 IR 计算，但报告页看不到超额，归因只能手工算。

## 改动点

1. **真实胜率/盈亏比**：同标的按时间 FIFO 配对买卖，逐笔计算已实现盈亏；胜率 = 盈利笔数 / 已平仓笔数，盈亏比 = 平均盈利额 / 平均亏损额；未平仓不计入；部分平仓按比例结转成本。删除占位实现，两条计算路径收敛为一个口径。
2. **错误留痕**：`backtest_run` 增加 error 字段（迁移 SQL + bootstrap DDL 同步，幂等）；回测失败时落异常摘要（类型 + 首行消息，截断）；报告 API 对 failed run 返回原因。
3. **基准落库**：绩效输出补 `benchmark_return`、`active_return`（区间累计口径），报告 API/前端直接展示"绝对 / 超额"两行。

## 验收

- [x] 胜率配对逻辑单测：全平、部分平仓、未平仓排除、亏损配对、同日多笔
- [x] 历史 Sequoia runs 重算后胜率不再是恒 0.5（或明确说明无法重算的边界）
- [x] 构造一次 failed 回测，error 字段可查询且报告 API 可见
- [x] 报告返回 `benchmark_return`/`active_return`，前端展示超额
- [x] 旧配置回测的成交与净值逐笔不变（仅胜率/盈亏比字段口径变化）
- [x] `ruff check` 通过

## 实现（2026-12-05）

### 真实胜率/盈亏比

- `quant/backtest/performance.py`：`_closed_trade_pnls` 按标的时间 FIFO 配对，
  部分平仓按比例结转成本与费用；`calculate_win_rate` / `calculate_profit_loss_ratio`
  全部走该口径，未平仓不入分母，无亏损时盈亏比为 0。
- 单测补齐全平、部分平仓、未平仓、同日多笔与历史明细；run 48 之后走同一口径，
  重算值与库中既有值一致，确认两条路径已收敛。

### 历史重算

- 新增 `scripts/repair_backtest_metrics.py`：从 `result_path` 的 trades 重算两字段，
  同时写回结果 JSON 与 `backtest_run.metrics`，仅改动这两个键，成交与净值原样保留。
- 实际修复 runs 4–17（Sequoia 系 run 5–13 的假 50% 胜率 / 1.0 盈亏比）；
  重跑幂等（第二次 `changed: []`）。runs 14/15/52/54–57 无结果文件，无法重算，
  其失败原因仍只能依赖当时日志。

### 错误留痕

- `scripts/migrate_backtest_error_20261205.sql` + `bootstrap_db.sql` 增加
  `backtest_run.error text`（幂等 `ADD COLUMN IF NOT EXISTS`，已应用到本地 PG）。
- `_execute_backtest` 失败/取消时写 `"{ExceptionType}: {首行消息}"`（截断 500 字），
  `_finish_run` 统一落列；服务重启收口的遗留 running 记录也补写原因。
- `list_backtest_runs` / `backtest_report` 读出 error 列，旧记录回退读取
  `metrics.error`；前端失败/取消提示直接展示 `run.error`。
- 验证：构造失败回测后库中 error 可查、报告 API 与详情页均显示
  `RuntimeError: ...`；临时记录已清理。

### 基准落库与展示

- `PerformanceMetrics` 新增 `benchmark_return` / `active_return`（区间累计口径，
  与 `daily_returns` 取交集后复利），随 `metrics_dict()` 自动进入回测 JSON 与 API。
- 回测报告页指标卡新增「基准收益」「超额收益」「胜率」「盈亏比」；旧报告缺基准
  数据时显示 `-`，不伪造 0。
- 实测 run 89（2024-11-01~2024-12-31）：总收益 11.15%、基准 1.15%、超额 9.99%，
  胜率 54.17%、盈亏比 4.69，浏览器页面显示一致。

### 验证

- `python -m pytest tests/test_performance_metrics.py tests/test_backtest_symbol_scope.py
  tests/test_ticket25.py tests/test_ticket21.py tests/test_strategy_health.py`：72 passed。
- `vitest run src/pages/BacktestPage.test.js`：13 passed。
- `ruff check` 涉及文件全部通过。
- 注意：本票开工前置「票 73–83 在途工作已提交」未满足（本轮按要求未做 git 提交）。
