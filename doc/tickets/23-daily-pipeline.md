# 23: 日终主链路 8 步编排（幂等）

**What to build:** 交付日终主链路编排（交易日收盘后运行）：①双源拉当日数据 ②交叉校验+日历对账补缺 ③复权事件修正检测 ④因子增量重算 ⑤策略打分 TopN ⑥生成榜单+因子贡献+入选原因标签 ⑦事后胜率回填 ⑧快照落盘/推送。全部步骤幂等、pipeline_run 日志全量落盘、崩溃恢复 = 重跑当日（按数据快照日确定性重算）。每步失败有明确处理（重试/告警/空榜+告警）。规格：详细设计 §9。

**Blocked by:** 21 验证九条 + 三配置报告；22 事后胜率追踪

**Status:** done

- [x] 手动触发单日全链路成功出榜单
- [x] 同日重跑两次，所有落库/落盘结果一致（幂等测试）
- [x] 中途崩溃后重跑能恢复且结果一致
- [x] 每步失败处理与日志齐全
- [x] 入选原因标签（涨停/龙虎榜/情绪等）随榜单输出

**执行备注：**

- 新增 `quant/pipeline/daily.py`：8 步编排 `ingest → cross_check → adjust → factors → signals → publish → hit_tracking → delivery`。
  - 重试：每步最多 `max_retries` 次；失败策略 `ingest/factors/publish` 中止后续（run failed），`signals` 出空榜后继续，其余软步骤告警继续（run degraded）。
  - 后端步骤返回 `detail["warn"]=True` 记为 `warn`（链路继续、run degraded），用于交叉校验差异等“有告警但可继续”的情形。
  - 每次运行的 `pipeline_run`（trade_date + data_snapshot_date 唯一）先写 running，结束写 done/degraded/failed 与逐步 JSON；同键重跑覆盖，崩溃后直接重跑恢复。
  - `logs/pipeline/<trade_date>.jsonl` 追加 run_start / 每步结果 / run_finish 全量事件。
  - 告警：失败步骤汇总走 `alert_webhook_url`；`notify_on_success=True` 时按 `strategy_webhooks` 一策略一机器人推送，未配置则回落全局汇总。
- 新增 `quant/pipeline/backend.py`（`DefaultBackend`）：串起现有模块——双源增量拉取（7 日重叠）→ 日历补缺 + 抽样交叉校验 → 除权事件回溯窗口 → 因子增量重算 → 配置化策略打分 → 榜单原因标签落库 → 事后胜率回填（近 60 日）→ 快照 `data/snapshots/signals/<date>.parquet/.json`（原子写）。
- 新增 `quant/pipeline/reasons.py`：入选原因标签 `涨停/炸板/连板/龙虎榜/情绪`，基于 `limit_pool` 与 `top_traders`；因子标签保持在前，同标签去重。
- 新增 `quant/pipeline/notify.py`：钉钉文本 webhook 与测试用记录器。
- 新增 `scripts/run_pipeline.py`：手动触发 CLI（`--date/--mode/--strategies/--force/--notify/--skip-hit-tracking/--no-snapshot`），非交易日默认退出码 2。
- Schema：`scripts/bootstrap_db.sql` 新增 `pipeline_run` 表与索引（已应用到本地 PG）。
- 测试：`tests/test_ticket23.py` 23 项通过——单日全链路出榜、同日重跑字节级一致、崩溃（KeyboardInterrupt）后重跑与全新运行一致、ingest 中止/信号空榜降级/软步骤降级/publish 中止、重试次数、warn 降级与告警、告警失败不影响主链路、原因标签与去重、快照携带标签、成功推送路由、PG UPSERT/收尾 SQL、参数校验、JSONL 日志。全量 355 通过。
- 生产前置：全市场日线/指数/因子数据与 active 策略配置就绪后即可跑通并出真实榜单；本仓当前仅有 600519.SH 样例数据、无 active 策略，故未做真实全市场运行。

## 2026-11-02 验收补记：首次真实全市场 8 步跑通

上一条「生产前置」在今天被实测替换。**`pipeline_run` 首行**：`#5 trade_date=2026-10-30, data_snapshot_date=2026-10-30, mode=manual, status=degraded`，`19:18:14 → 20:18:18`（60 分 04 秒）。逐步实测：

| 步骤 | 状态 | 关键 detail |
|---|---|---|
| ingest | **warn** | 5,575 只、写入 1,027,383 行、成功 5,571 / 空 0 / 失败 5；alt 刷新 fund_flow 5,217、limit_pool 78、margin 2,118、top_traders 601、valuation 900、financials 550、industry 5,221；`failures.events = SourceBanned`（baostock 封禁） |
| cross_check | ok | 抽样 5 只、0 处差异、日历缺口 0 |
| adjust | ok | 8 个除权日 → 触发 18 个交易日因子重算 |
| factors | ok | 24 个 active 因子 × 18 日 = 1,260,344 行、血缘 24 条、`skipped_names=["limit_down_reversal"]`（retired，见票 51） |
| signals | ok | 126 条、9 个策略、failures 空 |
| publish | ok | 市场涨停 47 / 炸板 31；榜单 M3演示 30、多因子综合 30、动量反转 30、RPS 突破 20、龙头战法 15、涨停洗盘 1、机构抱团 0、价值低估值 0、趋势跌停反包 0 |
| confirm | ok | RPS 动量突破 lift 0.5625、hit_rate 1.0（sample 29 / history 96）；涨停洗盘、趋势跌停反包 因「历史候选 0 条 < 最小样本 20」跳过 |
| hit_tracking | ok | 796 行、6 个策略分区 |
| delivery | ok | `data/snapshots/signals/2026-10-30.parquet`，9 个策略 |

三点必须记清楚：

1. **`degraded` 不是崩溃**：ingest 步返回 `warn=True`（5 只票抓取失败 + alt `events` 被 baostock 封禁），软降级继续跑，`error=null`。票面「每步失败处理与日志齐全」由此第一次拿到真实证据。
2. **60 分钟里约 27 分钟是一只票的网络卡死**（19:38:42→20:05:38，`strace` 见主线程 `read(fd 5)` 逐块 trickle、对端已 CLOSE-WAIT）。修复见票 30 的「2026-11-02 补记：单标的硬超时」。本次运行进程加载的是旧代码，**带超时的版本尚未经过一次真实夜运行验证**。
3. 三个策略当日 0 条榜单（机构抱团、价值低估值、趋势跌停反包）其中至少趋势跌停反包的原因已确认是打分项 `limit_down_reversal` 为 retired 且不重算（票 51）；另两个的归因**未验证**，挂在票 51 的验收条件上。新鲜度据此把「跑通但 0 条」与「压根没跑」分开判定（票 33 补记）。

- 本次运行后 `scripts/check_freshness --date 2026-10-30`：日线 5,569/5,579（99.8%）通过、24 个因子当日齐备、9 个策略当日齐备。
- `scripts/validate_m0.py` 仍未通过：OHLCV 抽样 182/200（91.0%，18 项因封禁未校验）、qfq 收益率一致性 0/10 通过（10 项全部 unverified = `SourceBanned`）、退市股 35/337（10.4%，253 只无日线） ⇒ M0 的完成仍卡在 baostock 封禁，不由本链路代码决定。
- 全量测试：`839 passed`；`ruff check .` 干净。
