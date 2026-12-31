# 112: 发布、审批与锁箱 API

**What to build:** 暴露试发布、审批、发布、回滚、发布记录与锁箱访问端点；单人环境走降级审批（二次确认 + 必填理由 + 审计标记），锁箱访问强制确认并记账。

**Blocked by:** 110, 111

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- 设计与错误码：`publish/preview` 返回 diff/blocking/warnings；`publish/approvals` 创建审批单；`publish` 需 approval；`rollback` 到指定版本。
- 单人环境决策：同一账号可发布，但必须二次确认 + 理由，`publish_record.approval_mode='degraded_single'`；结构上预留审批人角色，不新建账号。
- 锁箱决策：同一账号，访问前勾选“确认消耗锁箱” + 填理由，写 `research_lockbox_access`；一个 campaign 默认只开一次。

## 改动点

1. 端点：`POST /publish/preview`、`POST /publish/approvals`、`POST /publish`、`POST /rollback`、`GET /publish`。
2. 审批单：理由必填；发布人=审批人时写降级标记；审批记录追加写，不原地改。
3. 锁箱：`POST /campaigns/{id}/lockbox` 记录访问人、候选、读取指标、之后是否修改；第二次起需书面理由并作废旧锁箱。
4. 预览阻断项不可绕过；`blocking` 非空时发布 409。
5. 审计：`app_audit_log` 记录发布/回滚/锁箱。

## 验收

- [x] 预览返回 diff/blocking/warnings，试发布未通过时发布被拒
- [x] 缺少审批单或理由时发布会拒
- [x] 单人发布记录带 `approval_mode=degraded_single`
- [x] 锁箱访问需显式确认，记录完整，第二次访问被标记
- [x] 回滚生成新版本且审计可查
- [x] API 测试通过，`ruff check` 通过

## 验收记录（2026-12-12）

- 新增 `publish_approval`（追加写，不原地改）与锁箱重复访问标记：
  - 迁移 `scripts/migrate_publish_approval_20261212.sql`：建 `publish_approval`；`research_lockbox_access` 增加 `access_no`/`supersedes_access_id`。`bootstrap_db.sql` 同步；本地 `quant` 库已应用。
- `quant/research_ai/publish.py` 新增 `preview_publish`：
  - 对比当前 active 与最终候选输出字段级 `diff`（path/change/before/after）；状态类问题进 `blocking`（`TRIAL_NOT_SCORED`/`ARTIFACT_MISSING`/`ENVELOPE_MISMATCH`/`CONFIG_HASH_MISMATCH`/`BASELINE_CHANGED`/`FACTOR_STATE_CHANGED`），`normal` 基线变化阻断、`rebase` 给出 `REBASE_APPLIED` 警告并预览重基结果；不写任何表。
  - 幂等重放识别：已存在同 `snapshot_id + final_hash + mode` 的 `publish_record` 时标记 `replayed=true` 并清掉基线变化阻断，重复发布可返回原结果。
- `quant/api/routers/lab.py` 新增端点：
  - `POST /publish/preview`（owner 校验）；`POST /publish/approvals`（理由必填；同人需 `confirm=true` 记 `degraded_single`，异人记 `dual`；返回 `approval_id`）；`POST /publish`（`approval_id` 必填，校验 snapshot/trial/strategy 三元一致；先跑预览，blocking 非空 409 `PUBLISH_BLOCKED`；事务内发布）；`POST /rollback`（回溯指定版本生成新版本，`snapshot_id=NULL`、`mode=rollback`；同内容且无历史回滚 409 `ROLLBACK_NOOP`；重复回滚幂等返回原 `publish_id`）；`GET /publish`（按 campaign/snapshot/策略/状态/模式过滤，owner 隔离）；`POST /campaigns/{id}/lockbox`（必须 `confirm=true`；首次开锁箱记理由/指标/候选；第二次起需 ≥10 字书面理由，新记录 `access_no=2` 且 `supersedes_access_id` 指向旧访问，旧锁箱视为作废）。
  - 审计：`app_audit_log` 追加 `publish_approval`/`publish`/`publish_rollback`/`lockbox_access`，detail 带版本、审批模式、生效日与锁箱重复标记。
  - 错误码：`APPROVAL_NOT_FOUND`(404)、`APPROVAL_MISMATCH`/`APPROVAL_REQUIRED`/`PUBLISH_BLOCKED`/`LOCKBOX_CONFIRM_REQUIRED`(409)、`ROLLBACK_TARGET_NOT_FOUND`(404)、`ROLLBACK_NOOP`(409)、`LOCKBOX_REASON_TOO_SHORT`(422) 等补入状态映射。
- 新增 `tests/test_lab_publish_api.py`（6 项，独立 schema `lab_publish_test`，克隆 13 张相关表）：
  - 预览 diff 非空、无人为改动时 blocking/warnings 为空；审批缺失 422、未知审批 404、目标不一致 409；降级审批发布成功落版本与 `approval_mode`、重复发布幂等且不新增版本；`GET /publish` 过滤与审计计数正确。
  - 未评分/缺产物试验预览进入 blocking，发布 409 `PUBLISH_BLOCKED` 且不产生版本/记录。
  - 线上人工改版后 `normal` 预览报 `BASELINE_CHANGED`，`rebase` 预览 `REBASE_APPLIED` 且发布后保留人工字段（`max_weight`）与候选字段（`top_n`）。
  - owner 隔离：他人预览/审批 403，列表只含本人记录，super 跨 owner，越权回滚 403。
  - 回滚生成 v3、`snapshot_id=NULL`、审计可查；同内容回滚 409 `ROLLBACK_NOOP`；重复回滚幂等；未知版本 404；空白理由 422。
  - 锁箱未确认 409 且零写入；首次记录完整（actor/理由/指标去重/隐式快照）；短理由二次访问 422；二次访问 `access_no=2`、`repeat=true`、`invalidated_access_id` 指向首次；审计 2 条；他人访问 403。
- 回归：发布/研究子系统 10 个测试文件 80 项通过；`ruff check` 与 `ruff format --check` 通过。

## 延后说明

- 真正的双人审批需要新增审批人角色与账号，留待多人使用场景；本票只留结构与字段。
