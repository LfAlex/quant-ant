# 109: `ai_research_trial` 任务接入与 worker

**What to build:** 注册 `ai_research_trial` 任务类型并实现 worker：复用现有回测主链路跑单候选，支持取消、超时、心跳、僵尸回收与进度；一个 task 承载一代多候选，用 `task_work_item` 记录每个候选。

**Blocked by:** 106, 107

**Status:** done
**Triage:** ready-for-agent

## 背景

- `TASK_KINDS` 在 `quant/tasks/service.py:18`，DB CHECK 已由票 92 加新 kind。
- Dispatcher handler 字典在 `quant/api/app.py:290`，并发默认值在 `quant/tasks/dispatcher.py`。
- 设计 8：并发 1、超时 1800 秒、取消走 `cancel_requested_at`、僵尸回收置 `abandoned`、trial 同步 `failed/WORKER_LOST`。

## 改动点

1. `research_ai/worker.py`：handler 入口 `run_research_trial`，调用编译器产物与现有回测主链路，产物写 `research_artifact`。
2. 任务注册：`TASK_KINDS`、dispatcher handler、`definitions.py` 默认参数与进度口径；`RESEARCH_TRIAL_CONCURRENCY`、`RESEARCH_TRIAL_TIMEOUT_SECONDS`。
3. 取消：阶段边界检查；超时置 `failed/TIMEOUT`，不留 running。
4. 心跳/租约：进程崩溃由现有回收置 abandoned，trial 同步失败。
5. 一个 task 多个 `task_work_item`，记录候选、状态、产物、错误。
6. worker 绝不写 `strategy_config`，只写研究表与产物。

## 验收

- [x] 新 kind 可调度，`task_run` 与 `task_work_item` 正确落库
- [x] 中途杀进程后任务 `abandoned`、trial `failed/WORKER_LOST`，无半份产物引用
- [x] 取消与超时进入明确终态
- [x] 一代多候选只建一个 task，work item 数等于候选数
- [x] worker 路径不产生 `strategy_config` 行（断言）
- [x] 相关测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- 新增 `quant/research_ai/worker.py`：`enqueue_research_trials`（campaign 行锁 + 同代复用 task + 合并候选、绑定 `research_trial.task_id` 与 `task_work_item`）、`execute_research_trial`（单候选复用回测主链路，支持注入 runner；阶段边界检查取消/超时，心跳走 `task_service.progress`）、`_persist_result`（原子写 `result.json` + sha256，事务内落 `research_artifact`/`research_metric`，再 `succeeded→scored`）、`reap_stale_tasks`（租约 + `FOR UPDATE SKIP LOCKED` 置 `abandoned`、trial/work item `failed/WORKER_LOST`）。
- 任务接入：`TASK_KINDS` 加 `ai_research_trial`；dispatcher 默认并发 1 并新增 `stale_reaper` 钩子；`definitions.py` 仅支持立即/一次性、校验 `campaign_id/generation_id/trial_ids`、进度总数取候选数；`app.py` 注册 handler、按设置注入并发与回收租约；新增配置 `research_trial_concurrency`、`research_trial_timeout_seconds`（默认 1/1800）并同步 `.env.example`。
- 超时在结果落库前拦截：`state["timed_out"]` 时直接抛 `BacktestCancelled`，避免 scored 与 failed 不一致；取消与超时分别落 `cancelled/CANCELLED` 与 `failed/TIMEOUT`。
- 测试：`tests/test_research_worker.py` 7 个用例全通过（单 task 多 work item、批量成功落产物、取消、超时、部分失败继续、僵尸回收、跨代候选拒绝）；worker 路径断言 `strategy_config` 行数不变。`ruff check` 与 `ruff format --check` 通过。
