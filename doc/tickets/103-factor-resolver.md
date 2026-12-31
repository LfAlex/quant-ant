# 103: 配置解析层（基线/patch/补全/权限/冻结区）

**What to build:** 实现 `research_ai/resolver.py`：把基线策略解析成完整配置，应用 patch、默认值审计、字段权限、冻结区与跨字段校验，任何不合法输入返回明确错误码。

**Blocked by:** 92, 101

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 4.2、落地 4.2 与错误码表：

- 基线五类错误：不存在、过期、被改动、同名多个 active、跨 owner；
- 缺字段三类：可默认（回显 `defaulted_fields`）、必须显式（阻断）、未知字段（`UNKNOWN_FIELD`）；
- 冻结区：区间、基准、费用、滑点、参与率、初始资金；
- `unset` 与 `set null` 语义不同，不能混用；
- 权重归一化不暗改未点名因子，降为 0 被拒绝。

## 改动点

1. 基线解析：按 name + owner + version 取；比对 `lineage->>'config_hash'`；错误码 `BASELINE_NOT_FOUND/STALE/CHANGED/AMBIGUOUS/FORBIDDEN`。
2. patch 应用：只允许白名单字段；`extra=forbid`；冻结区拒绝（`FIELD_FROZEN`）；未授权字段 `FIELD_FORBIDDEN`。
3. 默认值补全：记录 `defaulted_fields`，必须显式的缺失返回 `REQUIRED_FIELD_MISSING`。
4. 跨字段校验：退出规则、确认规则、阈值可行性（`THRESHOLD_INFEASIBLE`）、权重和（`WEIGHT_SUM_INVALID`）。
5. 与基线等价返回 `NOOP_PATCH`，不建 trial。
6. 复用/扩展 `StrategyConfig` 与 `config_schema_version`，解析结果可哈希。

## 验收

- [x] 五类基线错误分别返回对应错误码，不静默取最新
- [x] 三类缺字段行为正确，`defaulted_fields` 回显
- [x] 冻结区任何修改被拒并留痕
- [x] `unset` 与 `set null` 产生不同结果
- [x] 权重归一化后和为 1，未点名因子不被暗改，0 权重被拒
- [x] 等价 patch 返回 `NOOP_PATCH`
- [x] 单测覆盖上述场景，`ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/research_ai/resolver.py`：
  - `resolve_baseline(conn, name=..., owner_id=..., version=None)`：version 缺省只接受唯一 active（多个报 `BASELINE_AMBIGUOUS`，零个报 `BASELINE_NOT_FOUND` 并附可用版本，不猜）；指定 version 时可返回 draft/retired 作研究父版本。同名存在其他 owner 的策略报 `BASELINE_FORBIDDEN`，不跨 owner 取用。
  - hash 口径：调用方声称的 `expected_hash` 不符报 `BASELINE_STALE`；快照登记的 `base_config_hash` 或 `lineage->>'config_hash'` 与当前配置不符报 `BASELINE_CHANGED`；lineage 缺 hash 时解析后回填。行内 `config_schema_version` 高于当前报 `CONFIG_SCHEMA_UNSUPPORTED`。
  - `PatchOp(op, path, value)`：`set` 覆盖单一路径、`unset` 删除键（回到默认），两者审计上可区分（`applied_ops` vs `removed_fields`）；数组整体替换，支持列表下标。
  - 字段权限：`ALLOWED_PATH_PREFIXES` 白名单；`FROZEN_PATHS` 与任何 `backtest.*` 一律 `FIELD_FROZEN`（冻结区先于白名单判断，否则 `backtest.*` 会被更泛的 `FIELD_FORBIDDEN` 抢先）；`risk.*` 与 `portfolio.max_weight/turnover_cap/industry_max_weight/industry_max_deviation` 只许收紧，放宽报 `FIELD_FORBIDDEN`。
  - `apply_weight_deltas`：增量只作用于被点名因子，整体按 `sum=1` 归一化；`FACTOR_NOT_IN_CONFIG`/`WEIGHT_NON_POSITIVE`/`WEIGHT_SUM_INVALID`；未点名因子的实际变化进 `collateral_changes`，不静默改动。
  - Schema 校验复用 `StrategyConfig`（`extra=forbid`），pydantic 错误映射为 `UNKNOWN_FIELD`/`FACTOR_NOT_FOUND`/`INVALID_VALUE`/`WEIGHT_SUM_INVALID`/`WEIGHT_NON_POSITIVE`/`CONFIRM_REQUIRED`/`EXIT_RULE_MISSING`/`EXIT_RULE_CONFLICT`/`REQUIRED_FIELD_MISSING`，全部错误明细放在 `detail.errors`。
  - 补全审计：`SAFE_DEFAULT_NOTE` 表驱动，`unset` 后缺席的默认字段回显到 `defaulted_fields` 与 `warnings[DEFAULTED_FIELDS]`；`REQUIRED_EXPLICIT`（name/factors/exit_rules）缺失报 `REQUIRED_FIELD_MISSING`（short_term 的 confirm 由 schema 校验报 `CONFIRM_REQUIRED`）。
  - `NOOP_PATCH`：解析后 `config_hash` 与基线一致直接拒绝，不进入可行性体检；阈值可行性通过可注入的 `feasibility(config)` 回调检查，`threshold_infeasible` 报 `THRESHOLD_INFEASIBLE`，`data_unavailable/not_measured` 记 `DATA_UNAVAILABLE` 警告。
  - 结果 `ResolvedConfig` 暴露 `config/config_hash/config_schema_version/defaulted_fields/normalized_fields/removed_fields/applied_ops/collateral_changes/warnings` 与 `to_dict()`，可直接落库或做 trial 登记。
- 测试：新增 `tests/test_resolver.py` 10 项，覆盖五类基线错误、lineage 篡改与回填、unset/set null 与默认审计、冻结/白名单/只许收紧、权重归一化与 collateral、schema 错误映射、必填/退出规则/confirm 边界、阈值可行性、NOOP 与 schema 版本；相关 `test_research_snapshot/test_factor_versions/test_factor_values/test_config/test_strategy_health` 41 项通过，`ruff check` 与 `ruff format --check` 通过；全量 Python 测试 2283 passed（含票 104/105 新增 21 项）。

## 延后说明

- `CONFIRM_REQUIRED` 经本票的基线+patch 路径不可达（style 与 confirm 整组都不在可调白名单，合法基线必带 confirm）；该映射供票 105 从模板/原始配置构建时使用。
- 可行性回调由后续编排/API（票 111/117）绑定到 `FeasibilityChecker`，本票只定义 `THRESHOLD_INFEASIBLE` 契约。
- 发布时的乐观并发（快照 `base_config_hash` 对线上 active）在票 110 按本票的 `BASELINE_CHANGED` 口径接线。
