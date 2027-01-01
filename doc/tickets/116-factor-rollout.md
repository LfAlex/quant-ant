# 116: 因子升级级联（范围判定 / 预演门禁 / 批次回滚）

**What to build:** 因子发新版本后，按血缘圈定受影响策略，两阶段预演与提交：逐策略过 A 集，只改因子版本，支持 `partial` 与 `all_or_nothing`，批次可整体回滚，并标记 `stale_research`。

**Blocked by:** 103, 110

**Status:** done（本地验收）
**Triage:** done

已验证新旧版本对照、费用和回撤门禁、冗余检查、清单漂移、混合批次及回滚。生产未启用。[验收记录](../local-validation-20261231.md)

## 背景

设计 3.8、7.5、10.2、落地 4.11：

- 范围由 `lineage.factor_versions` 判定，不是“同名 active 全改”；
- `pin` 与跨 owner 默认排除；
- 预演不写 `strategy_config`；提交逐策略过 A 集；
- 配置 diff 只允许因子版本字段，权重/阈值/退出字段零改动；
- `partial` 允许失败项留旧版本，`all_or_nothing` 有失败项整批不提交；
- 预演后策略被改动 → `ROLLOUT_ITEM_STALE`。

## 改动点

1. `research_ai/rollout.py`：范围判定（命中/排除/隐式跟随三类）、预演门禁、批量追加版本、批次回滚。
2. 复用票 110 的 `bump_strategy_version`；逐项乐观并发。
3. 端点（5 个）：preview、detail、approvals、commit、rollback。
4. 开关：`ROLLOUT_ENABLED=False`、`ROLLOUT_MAX_TARGETS=50`、`ROLLOUT_INCLUDE_CROSS_OWNER=False`；默认只允许 `partial`。
5. `stale_research`：受影响的旧研究结论打标并在报告提示复核。

## 验收

- [x] 范围按 lineage 准确圈定，pin/跨 owner 被排除并列出原因
- [x] 预演不写 `strategy_config`
- [x] 逐项门禁失败在 partial 下 skipped、all_or_nothing 下整批拒绝
- [x] 配置 diff 只有因子版本字段
- [x] 批次回滚后全部回到 `from_version`
- [x] 预演后改策略触发 `ROLLOUT_ITEM_STALE`
- [x] 单批超限拒绝；开关默认关闭
- [x] 相关测试与 `ruff check` 通过

## 延后说明

- 本票在 M3 开启；跨 owner 纳入、自动提交不在首版范围。
