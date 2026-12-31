# 107: 研究编排器（幂等、预算原子扣减、状态机）

**What to build:** 实现 `research_ai/orchestrator.py`：回合推进、动作去重、预算原子预占、campaign/trial 状态机、代级收敛与诊断汇总；并发重复提交不产生重复候选或预算超支。

**Blocked by:** 92, 105

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 7.2：

- 试验状态：`received → validated → queued → running → succeeded|failed|cancelled → scored`；
- 项目状态：`draft/running/paused/budget_exceeded/converged/awaiting_review/completed/rejected`；
- 去重、建任务、预算预占在同一事务内；行锁或版本号；
- 预算原子扣减，不先查后写；
- 预算触顶分级：70% 告警、85% 暂停新分支、95% 停止新实验、100% 拒绝。

## 改动点

1. 幂等：`idempotency_key` + `spec_hash` 唯一；重复提交返回原结果，不新建 trial。
2. 预算：Token、费用、trials、CPU 小时、墙钟、发布次数统一预占；worker 失败预算不回滚但记失败原因；人工追加留审计。
3. 状态机：非法迁移拒绝（`CAMPAIGN_NOT_RUNNING`）；信封 campaign/generation 不一致报 `ENVELOPE_MISMATCH`。
4. 代级：冻结参数、最终 `N_trial/N_eff`、PBO 输入矩阵、统一重排。
5. 诊断汇总：门禁结果、`defaulted_fields`、失败原因聚类、数据不可用原因。
6. 总开关关闭时拒绝动作。

## 验收

- [x] 同一动作重复提交只产生一个 trial 与一次预算扣减
- [x] 两线程并发提交不会超预算
- [x] 状态非法迁移返回明确错误，不写半状态
- [x] 70/85/95/100% 触顶行为符合分级
- [x] 代末统一 `N_trial` 重排候选
- [x] 单测覆盖幂等、并发、预算、状态机，`ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/research_ai/orchestrator.py`：
  - `OrchestratorError(code, message, detail)`：`CAMPAIGN_NOT_FOUND/CAMPAIGN_NOT_RUNNING/GENERATION_NOT_FOUND/GENERATION_OPEN/GENERATION_CLOSED/ENVELOPE_MISMATCH/INVALID_TRANSITION/TRIAL_NOT_FOUND/IDEMPOTENCY_CONFLICT/RESEARCH_DISABLED/BUDGET_EXCEEDED/BUDGET_BRANCH_PAUSED/BUDGET_EXPERIMENTS_STOPPED/INVALID_VALUE`。
  - 提交事务：`FOR UPDATE` 锁 campaign 行 → 幂等键回放 → `(campaign_id, spec_hash)` 去重 → 总开关/项目状态/信封（generation 属于 campaign 且 open）→ 预算分级门 → 预占 usage → 建 trial（`received`）+ 写 `research_action`，全部同一事务；并发提交在行锁上串行，预算在锁内读改写，不先查后写。
  - 幂等：同 `idempotency_key` 重复提交返回原结果（`status="idempotent"`，不查预算、不建 trial）；换 key 同 `spec_hash` 返回原 trial（`status="duplicate"`，记 action 但不扣预算）；幂等键跨项目冲突报 `IDEMPOTENCY_CONFLICT`。
  - 预算：维度 `tokens/cost_cny/trials/cpu_hours/wallclock_hours/publish_count`，未登记预算的维度不限量；`budget_level` 阈值 70% 警告、85% 暂停新分支（`propose_strategy`/因子类）、95% 停止新实验（仅控制动作放行）、100% 拒绝一切并置项目 `budget_exceeded`；拒绝在提交事务提交后抛出，避免回滚掉状态变更；`reserve_budget/check_budget` 供 worker 与人工追加复用。
  - 状态机：`transition_campaign` 覆盖 `draft→running/rejected`、`running→paused/budget_exceeded/converged/awaiting_review/rejected`、`paused→running/budget_exceeded/rejected`、`budget_exceeded→running/paused`、`converged→awaiting_review/running`、`awaiting_review→completed/rejected`；`transition_trial` 覆盖 `received→validated→queued→running→succeeded|cancelled|failed→scored`（另含 `skipped`），非法迁移 `INVALID_TRANSITION`，守卫 UPDATE 校验状态未被并发改动，终态写 `finished_at`。
  - 代级：`open_generation` 单项目只允许一个 open 代；`close_generation` 行锁下统计最终 `N_trial`、写 `N_eff/PBO/收益矩阵引用/冻结参数`，converged 时项目同步 `converged`、budget_exceeded 时同步项目状态；`rank_candidates` 用统一最终 `N_trial/N_eff`（`expected_max_sharpe` + `psr_from_moments`）重算 DSR 并排序，样本/统计不可用的候选排最后，不伪装通过。
  - 诊断：`diagnostics` 汇总试验状态计数、`error_code` 失败聚类（含样本原因与 trial 列表）、`defaulted_fields` 频次与 `DATA_INSUFFICIENT/DATA_UNAVAILABLE` 数据不可用清单。
- 测试：`tests/test_research_orchestrator.py` 8 项（重复幂等只建一个 trial/一次扣减、换 key 同 spec 复用、总开关拒绝零写入、6 线程并发仅 2 次成功且 usage=2、70/85/95/100 分级与 `budget_exceeded` 落库、campaign/trial 状态机与 `ENVELOPE_MISMATCH`、代末统一 N 重排与重复关闭拒绝、诊断聚类）；使用真实 PG 克隆 schema；`ruff check`/`ruff format --check` 通过。

## 延后说明

- 跨 campaign 的 `N_trial/N_eff` 继承（按策略族 + 数据指纹 + 协议哈希）与失败结论跨项目复用（`spec_hash` 历史）在票 108/111 接线；本票只保证单项目内计数与去重。
- 任务创建、worker 状态推进（`validated→queued→running`）、取消/僵尸回收在票 109；本票 trial 停在 `received`。
- 发布次数与 Token/费用预算的登记分别由票 110/112 与模型回路（票 121）调用 `reserve_budget`；本票只定义统一预占入口。
