# 92: 研究子系统建表与存量字段迁移

**What to build:** 用一份迁移脚本落地 AI 研究子系统的全部新表、存量表字段与约束变更，并同步 `bootstrap_db.sql`，保证 fresh DB 与增量库结构等价。

**Blocked by:** —

**Status:** done（2026-12-12）
**Triage:** ready-for-agent

## 背景

需求见 `../../../doc/quant/AI策略协作设计/落地设计.md` 3.1。现状核对结论：

- `strategy_config` 没有 `config_hash` 列，哈希在 `lineage->>'config_hash'`，乐观并发要依赖表达式索引。
- `factor_registry` 是 `UNIQUE(name)` 单行，无法保存多版本定义，必须新建 `factor_version`。
- `factor_lineage` 唯一约束是 `(factor_name, data_snapshot_date)`，v3/v4 同日会互相覆盖。
- `task_run.kind` 带 CHECK，`quant/tasks/service.py:18` 的 `TASK_KINDS` 与之镜像。
- `/api/research` 已被研究档案占用，新路由用 `/api/lab`。

## 改动点

1. 新建 `scripts/migrate_ai_research_20261212.sql`，逐表落地《落地设计》3.1：
   - 研究：`research_campaign`、`research_snapshot`、`research_generation`、`research_action`、`research_trial`、`research_metric`、`research_artifact`、`research_memory`、`research_lockbox_access`、`model_usage`。
   - 发布与版本：`publish_record`、`factor_version`、`factor_rollout`、`factor_rollout_item`、`market_rule_version`。
   - 其它：`research_hypothesis`、`risk_model_version`、`risk_model_artifact`、`rl_training_run`、`factor_value_manifest`、`factor_backfill_job`、`data_fingerprint`（票 99 使用）。
2. 存量 ALTER：
   - `task_run.kind` CHECK 增加 `ai_research_trial`。
   - `strategy_config` 增加 `origin`、`last_editor`、`ai_campaign_id`、`ai_trial_id`、`config_schema_version`、`source`（默认 `manual`）。
   - `factor_registry.source_type` CHECK 增加 `ai`。
   - `factor_lineage` 唯一约束改为 `(factor_name, factor_version, data_snapshot_date)`。
   - 增加 `strategy_config` 上 `((lineage->>'config_hash'))` 的表达式索引。
3. 同步 `scripts/bootstrap_db.sql`；新表必须能被测试 fixture 的 `CREATE TABLE ... (LIKE public.x INCLUDING ALL)` 克隆。
4. 迁移脚本可重复执行（`IF NOT EXISTS` / 先 DROP CONSTRAINT IF EXISTS）。

## 验收

- [x] 空库跑 `bootstrap_db.sql` 与“旧库 + 迁移脚本”结构一致（表、列、约束、索引逐项比对）
- [x] `factor_lineage` 同因子同日可同时存 v3 与 v4 两条记录
- [x] `task_run` 可插入 `kind='ai_research_trial'`
- [x] 迁移脚本重复执行无报错
- [x] `strategy_config` 的 config_hash 表达式索引被查询计划命中（EXPLAIN 验证）
- [x] `ruff check` 通过（如含 Python 变更）

## 验收记录

- 迁移在本地 `quant` 库连续执行两次通过；22 张新表与 4 张存量表的列/约束/索引，与临时 schema 中全新 `bootstrap_db.sql` 的结果逐项一致。
- 两条 `(name, v3/v4, 同日)` 血缘可并存；重复 `(name, version, date)` 被 `uq_factor_lineage_name_version_date` 拒绝；旧 `(name, date)` 唯一约束已不存在。
- 现有 63 条策略 `origin` 均为默认 `manual`；`ai_research_trial` 与 `factor_backfill` 两种任务类型可写入。
- 迁移开头对 `task_run/strategy_config/factor_lineage/factor_registry` 先取排他锁，避免与运行中 API/派发器的短事务发生锁顺序反转（首次执行实测死锁）。

## 延后说明

- 本票只建结构，不写业务逻辑；`data_fingerprint` 的写入在票 99，`factor_version` 的写在票 101。
