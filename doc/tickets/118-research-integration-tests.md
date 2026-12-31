# 118: 研究闭环集成测试与故障注入

**What to build:** 用测试 schema 跑通“建项目 → 提交动作 → 回测（假引擎）→ 诊断 → 试发布 → 发布 → 回滚”全链路，并覆盖并发、崩溃、预算、重放与不污染线上版本；作为 M2“无模型闭环”验收。

**Blocked by:** 109, 112

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 10.2、10.3、11.3；落地 10.2。关键断言：

- 并发发布同一快照只成功一个；
- worker 中途杀掉不产生半份产物；
- 预算预占后失败不回滚但记原因；
- 重放信号/日收益哈希一致；
- 200 个候选不产生 200 条 `strategy_config` 版本行；
- 研究侧与发布侧 `config_hash` 一致。

## 改动点

1. 集成测试文件（独立 schema，`LIKE public.* INCLUDING ALL`，新表加入 TABLES）。
2. 假引擎返回固定收益，隔离回测耗时。
3. 故障注入：进程杀、任务取消、超时、DB 断连重试。
4. 并发：双线程发布、双线程提交动作。
5. 重放：同快照/配置/种子重跑，哈希一致。
6. 200 候选批量：断言任务与版本行数。

## 验收

- [x] 全链路测试通过，试发布与正式发布可回滚
- [x] 并发发布仅一个成功，另一个明确错误或同一版本
- [x] 故障注入后任务进入明确终态，无半份产物引用
- [x] 预算断言符合约定
- [x] 200 候选不产生 200 条策略版本行
- [x] 重放哈希一致
- [x] `pytest` 全绿，`ruff check` 通过

## 验收记录（2026-12-12）

- 新增 `tests/test_research_loop.py`：独立 schema `research_loop_test`，18 张表 `LIKE public.* INCLUDING ALL`；模块级建/删 schema，函数级 `TRUNCATE` 并种子 active 基线与 `momentum_20` 因子。快照直接插入（`create_snapshot` 依赖交易日历与数据指纹，不适合单测隔离）；假引擎固定返回净值/日收益，隔离回测耗时。
- 用例（7 项）：
  1. 全链路：建项目/代次 → `submit_trial`（带默认字段）→ 入队 + 假引擎执行 → `diagnostics` 全 scored、默认字段计数 1 → `preview_publish` 无阻断、diff 为 `selection.top_n 30→20`、快照/候选/最终 hash 与 trial `resolved_config_hash` 同源 → `publish` 生成 v2（dual、T+1 生效）→ `rollback` 生成 v3；版本状态与发布记录（normal 1→2、rollback 2→3）逐条断言。
  2. 双线程并发发布同一快照：仅一个 `created=True`，另一个回读同一 `publish_id`；最终 2 个版本、1 条发布记录。
  3. 双线程提交同一 `spec_hash`（不同幂等键）：仅 1 条 trial，结果为一个 `created` + 一个 `duplicate`，两条 action，预算只扣 1。
  4. 进程杀故障注入：子进程真实启动 worker，假引擎写入 marker 后被 SIGKILL；断言 trial 停在 running、无 `research_artifact`、无 `research/` 目录；`reap_stale_tasks(lease_seconds=1)` 后任务 `abandoned`、trial `failed/WORKER_LOST`、work item failed，仍无 `result.json` 或半份产物引用。
  5. 预算：预算 2，首个候选假引擎抛“无 bar 数据”→ `DATA_INSUFFICIENT`，`usage.trials` 保持 1；诊断聚类与 `data_unavailable` 命中；第二个动作用满预算，第三个动作 `BUDGET_EXCEEDED`，trial 仍为 2。
  6. 重放：同快照/配置/种子跑两条 trial，产物 `content_hash` 相同、`result.json` 字节一致且与 sha256 吻合、指标行一致；worker 全程不新增 `strategy_config` 版本。
  7. 200 候选：200 条 trial 提交/入队/执行后全部 scored、200 份产物，`strategy_config` 仍为 1 行；随后逐个发布 200 个候选，均回读同一 `publish_id`、仅首次 `created=True`，最终仅 2 个版本与 1 条发布记录。
- 测试口径：取消/超时的明确终态已由 `tests/test_research_worker.py`（票 109）覆盖，本票不重复；当前链路没有 DB 重试层，“断连重试”不适用，进程杀后由租约回收兜底。
- 回归：`uv run python -m pytest -q` → **2351 passed**（64 warnings）；`uv run ruff check .` 通过；本次新增/修改的 4 个测试文件 `ruff format --check` 通过。注意必须用 `python -m pytest`（仓库根进入 `sys.path`，否则 `scripts` 命名空间包收集失败）。
- 顺带修复 5 个既有失败：未提交的 `strategy_config` 新列（origin/ai_*）与定时任务校验文案变更后，`tests/test_ticket18.py`、`tests/test_ticket53.py`、`tests/test_task_schedule_rules.py` 的测试桩/断言未同步；本票仅改测试，未改产品代码。
