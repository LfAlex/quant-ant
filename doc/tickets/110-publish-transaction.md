# 110: 发布事务（乐观并发、重基、回滚、幂等）

**What to build:** 实现 `research_ai/publish.py`：把研究草稿作为一个事务追加为线上版本；基线在研究期间变化时拒绝并重基；发布与回滚可审计、可幂等重放，`effective_from` 为 T+1。

**Blocked by:** 103, 106, 107

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- 线上哈希在 `lineage->>'config_hash'`，没有独立列。
- `save_strategy_config` 默认 active；研究 trial 绝不能写 `strategy_config`。
- 设计 4.9：发布单事务、幂等键 `snapshot_id + config_hash`；发布人不得与审批人同一人，单人环境降级为二次确认 + 必填理由并记录 `approval_mode=degraded_single`。
- 生效时机：`effective_from` 之前的下单仍按旧配置。

## 改动点

1. 统一规范化 `config_hash`：研究侧与 `save_strategy_config` 用同一函数与同一份完整配置。
2. 新增 `bump_strategy_version(conn, strategy_id, new_config, lineage, expected_config_hash)`：retire 旧 active + 追加新版本 + 乐观并发，供发布与级联共用。
3. 发布流程：校验快照/基线/因子状态/门禁 → 写 `publish_record` → 追加版本；冲突返回 `BASELINE_CHANGED`，重基后版本号连续。
4. 回滚：追加新版本回到旧配置，保留历史与产物；回滚本身免门禁，再发布按新发布处理。
5. 幂等：同 `snapshot_id + config_hash` 重复发布返回同一版本。
6. 审批：审批单与理由必填；记录 `approval_mode`；发布人/审批人关系按当前单人降级规则。

## 验收

- [x] 并发两次发布同一快照只产生一个版本，另一个返回同一版本或 `BASELINE_CHANGED`
- [x] 研究期间线上换版，发布返回 `BASELINE_CHANGED`，不覆盖
- [x] 重基后版本号连续、无空洞
- [x] 回滚生成新版本，历史版本/血缘/产物完整可查
- [x] `effective_from` 之前仍解析旧配置
- [x] 200 个候选跑完后研究命名空间下没有 200 条 `strategy_config` 行
- [x] 研究与发布 `config_hash` 一致，不误报 `BASELINE_CHANGED`
- [x] 相关测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- 新增 `quant/research_ai/publish.py`：
  - `canonical_config_hash`：研究侧与发布侧唯一哈希入口（等价 `StrategyConfig.config_hash`）；研究快照、trial `resolved_config_hash` 与发布写回的 `lineage.config_hash` 同源。
  - `publish`：事务内按策略名取 advisory lock（并发串行）→ `publish_record` 幂等回读 → `FOR UPDATE` 锁 active 行并做乐观并发 → 快照/trial 绑定与 `resolved_config_hash`、产物、因子版本状态校验 → 退休旧 active → 追加新版本 → 写发布记录。`mode='normal'` 基线变化报 `BASELINE_CHANGED`；`mode='rebase'` 把「快照基线 → 候选」字段级 diff 应用到当前线上配置。
  - `bump_strategy_version`：退休旧 active + `MAX(version)+1` 追加 + `expected_config_hash` 乐观并发，供发布与后续因子级联共用；只写 `strategy_config`，失败不落半成品。
  - `rollback`：把历史版本内容作为新版本再发（不删除），写 `mode='rollback'` 且 `snapshot_id=NULL`；重复回滚返回同一 `publish_id`。
  - `next_effective_date` + `resolve_effective_config`：`effective_from` 之前按 `publish_record` 链回退到旧版本，之后才解析新版本。
  - 单人审批降级：审批人=发布人时必须 `confirm=true` + 必填理由，记录 `approval_mode='degraded_single'`；双人记 `dual`。
- 迁移：`scripts/migrate_publish_20261212.sql` 给 `publish_record` 加 `approval_mode` 并允许 `snapshot_id` 为空（回滚），`bootstrap_db.sql` 同步新定义；本地 `quant` 库已应用。
- 测试：新增 `tests/test_publish.py` 11 项（发布落版本与记录、幂等重放、基线变化拒绝、重基保留人工改动且版本连续、双线程并发只产生一个版本、回滚与幂等、生效时点解析旧/新配置、单人降级确认、缺理由拒绝、因子退役拒绝、缺产物拒绝）；与 `test_research_worker/test_research_snapshot` 合计 25 项通过，`ruff check` 与 `ruff format --check` 通过。
- 延后：A 集门禁的量化项（成本不劣化/风险不放宽/相对改善/冗余/非退化）与重基后选择窗重跑属于 API 预览与集成测试（票 112/118）；本票的发布前置只做快照/绑定/产物/因子状态/审批五项硬校验。
