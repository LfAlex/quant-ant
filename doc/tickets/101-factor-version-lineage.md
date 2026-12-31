# 101: 因子版本表、版本化血缘与解析优先级

**What to build:** 让因子定义可以多版本共存、按 `(name, version)` 加载与复现，并把血缘唯一键切到版本维度；线上解析规则固定为“active 为默认、deprecated/retired 可被存量加载、staging 一律不可”。

**Blocked by:** 92

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- `factor_registry` 是 `UNIQUE(name)` 单行，`version` 只是当前版本号，历史定义无处存。
- `factor_lineage` 唯一约束缺少版本维度，v3/v4 同日只能二选一（迁移已由票 92 改键）。
- 设计 7.5：定义永不物理删除；定义不可原地修改；`pin` 时 AI 不得新增引用；加载失败兜底是继续跑上一个可加载版本并告警。

## 改动点

1. 新增唯一写入口 `register_factor_version(conn, spec, ...)`：写 `factor_version`（定义、状态、source_type、known_defect），并同步 `factor_registry` 当前指针；禁止两处各自写。
2. `get_factor_version(name, version)`：优先读 `factor_version`；状态规则按 7.5。
3. 解析入口：`resolve_known_factors()` 可注入、可 `cache_clear()`，去掉“重启才能识别新因子”。
4. 因子血缘写入带 `factor_version`；同版本重算哈希变化时报 `FACTOR_VALUES_DRIFT`，不覆盖。
5. 缺陷修复走新版本 + 旧版本 `known_defect`，不原地改。

## 验收

- [x] v3 与 v4 同因子同日在 `factor_lineage` 共存，互不覆盖
- [x] `staging` 版本不会被线上解析命中（`FACTOR_VERSION_STAGING`）
- [x] `deprecated`/`retired` 版本仍可被已发布策略加载
- [x] 定义不可原地改，变更必须发新版本
- [x] 同版本重算哈希不一致报 `FACTOR_VALUES_DRIFT`
- [x] `pin` 后 AI 新增引用被拒，存量引用不受影响
- [x] 相关测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/factor/versions.py`：
  - `register_factor_version` 是 `factor_version` 的唯一写入口；同 `(name, version)` 已存在时只允许更新展示元数据（`display_name`/`description`/`metadata`），`category`/`func_name`/`params`/`preprocess` 变化报 `FACTOR_VERSION_IMMUTABLE`。
  - active 注册会把同因子其他 active 版本降为 `deprecated`，并同步 `factor_registry` 当前指针（版本、定义、source_type）；staging 注册不触碰指针。
  - `get_factor_version` 优先读 `factor_version`；`staging` 默认抛 `FACTOR_VERSION_STAGING`，`allow_staging=True` 仅供预演；`deprecated`/`retired` 正常可加载。旧库未建版本表时按 `factor_registry` 当前版本兜底，`review` 映射为 `staging`。
  - `resolve_known_factors` 支持注入 loader、DB 解析与 `cache_clear()`；注册后自动失效缓存，不再需要重启。
- 血缘：`factor_lineage` 唯一键改为 `(factor_name, factor_version, data_snapshot_date)`；`record_factor_lineage` 同版本同日哈希变化不再覆盖，抛 `FactorValuesDrift`（`FACTOR_VALUES_DRIFT`，带旧/新哈希）；`get_factor_lineage` 支持 `factor_version` 精确查询，缺省按版本倒序取最新。
- pin：`ensure_ai_reference_allowed` 只拦截 AI 新增引用；已在血缘中的存量引用与 manual 来源不受影响。
- 测试：新增 `tests/test_factor_versions.py` 6 项，覆盖 active 降级与指针同步、staging 不可解析、定义不可变与展示元数据可改、v3/v4 血缘共存与漂移、pin 边界、注册后缓存失效；相关 `test_ticket10/15/58` 79 项通过，`ruff check` 与 `ruff format --check` 通过；全量 Python 测试 2244 passed。
- 遗留：`scripts/bootstrap_factors` 仍走 `register_factor` 维护 `factor_registry` 指针，本票不改变其生命周期语义；bootstrap 产物的版本化写入随票 102 的物化/回填接入统一入口。
