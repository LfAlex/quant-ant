# 100: 研究快照（策略/因子/数据/协议四类引用）

**What to build:** 实现 `research_ai/snapshot.py`：创建只读研究快照，绑定策略基线、因子版本、数据指纹区间与协议参数，按内容寻址并幂等。

**Blocked by:** 92, 99

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计文档 7.1–7.3、落地 4.1：

- 快照四类：策略基线（name/version/config_hash/owner）、因子版本映射、数据指纹区间、协议（研究窗/选择窗/锁箱、费用情景、覆盖率阈值、相关性阈值、种子）。
- 快照内容变化即生成新快照；线上换版不影响旧快照。
- 锁箱数据不在研究快照内；`data_snapshot_date` 必须早于锁箱窗起点。

## 改动点

1. `snapshot.py`：输入 campaign 与协议，解析当前 active 基线（校验归属与唯一性），收集因子版本映射与指纹区间，计算规范化内容哈希，写 `research_snapshot`。
2. 幂等：同内容返回同一 snapshot；内容变化生成新 snapshot；旧 snapshot 只读。
3. 读接口：按 snapshot_id 取策略/因子/数据/协议四类引用；任何写入路径不得修改已存在快照。
4. 锁箱排除：快照创建时校验数据截止日 < 锁箱起点，否则拒绝。
5. 缺因子/缺指纹/协议非法时返回明确错误码，不静默取最新。

## 验收

- [x] 同内容重复创建返回同一 snapshot_id
- [x] 线上策略换版后重建快照，旧快照内容与哈希不变
- [x] 缺因子或指纹区间不全时报错并列出缺失项
- [x] 数据截止日覆盖锁箱起点时拒绝创建
- [x] 快照可完整还原基线 config_hash 与因子版本映射
- [x] 单测覆盖幂等、换版、缺因子、锁箱四类场景
- [x] `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/research_ai/snapshot.py`：`create_snapshot` / `get_snapshot` / `canonical_hash` 与 `SnapshotRef`、`Snapshot`；错误统一 `SnapshotError(code, detail)`，覆盖 `BASELINE_NOT_FOUND`、`BASELINE_AMBIGUOUS`、`BASELINE_FORBIDDEN`、`FACTOR_NOT_FOUND`、`FINGERPRINT_INCOMPLETE`、`LOCKBOX_OVERLAP`、`PROTOCOL_INVALID`、`RULE_SET_MISSING`、`CAMPAIGN_NOT_FOUND`、`CONFIG_INVALID`。
- 基线：按 `name + owner_id` 取唯一 active 版本；`config_hash` 优先取 `lineage->>'config_hash'`，缺失时用 `StrategyConfig.config_hash` 现算并写回 lineage；项目 `base_strategy` 名称不一致时拒绝。
- 因子：取配置 `factors` 名称在 `factor_registry` 的当前版本，缺失一次性列出；不静默取最新。
- 数据：以当前最新可用交易日为 `data_snapshot_date`，用票 99 的 `fingerprint_range` 覆盖 7 个 scope 从研究窗起点到该日；缺任一日以 `FINGERPRINT_INCOMPLETE` 返回 scope 与缺失日期；区间哈希聚合为单个 `data_fingerprint`。
- 协议：必填研究窗/选择窗/费用情景/覆盖率/相关性/种子，窗口顺序与数值范围校验；`protocol_hash` 与 `content_hash` 使用键排序、去 None、浮点 6 位的规范化 JSON。锁箱窗不写入数据范围，`data_snapshot_date >= lockbox_start` 直接拒绝。
- 幂等：`ON CONFLICT (content_hash) DO NOTHING` 后回读；旧快照行无更新路径，换版只新增快照。
- `rule_set_hash` 取 `market_rule_version` 整表哈希；缺失时报 `RULE_SET_MISSING`。
- 测试：新增 `tests/test_research_snapshot.py` 7 项，覆盖幂等、换版旧快照不变、缺因子、缺指纹、锁箱重叠、四类引用还原与非法协议；相关 13 项（含指纹）通过，`ruff check` 通过；全量 Python 测试 2244 passed。
