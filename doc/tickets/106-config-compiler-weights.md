# 106: 动作编译器与权重归一化

**What to build:** 把合法动作编译成 `FactorSpec` 或 `StrategyConfig` 草稿：patch 合并、权重归一化、权重增量上限、模板取用与配置版本标记，全程不写 `strategy_config`。

**Blocked by:** 103, 104, 105

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- 编译链：`api → orchestrator → store / snapshot / resolver / compiler`，禁止反向依赖。
- `impl/README.md` 要求集成时加硬权重增量上限（±0.15）。
- `save_strategy_config` 默认 `status="active"`（`quant/strategy/store.py:46`），AI 侧绝不能直接调用。
- 策略模板来源是 `quant/strategy/factory.py`，且不能触发 `install_factory_configs`（默认 active）。

## 改动点

1. `research_ai/compiler.py`：
   - `patch_config`：resolver 解析 + diff；
   - `propose_strategy`：从 `factory_template_dict(name)` 取模板再叠加 patch；
   - `adjust_weights`：只改点名权重，归一化后校验，单次与累计偏差受上限约束；
   - `request_diagnostics` / `stop`：生成控制结果，不起 trial。
2. 权重规则：未点名因子不改；降为 0 拒绝；归一化和必须为 1；返回生效值与 diff。
3. 输出 `StrategyConfig` 草稿（含 `config_schema_version`、`defaulted_fields`、`resolved_config_hash`），仅存研究层。
4. 因子类动作暂不编译，返回 `ACTION_DISABLED`（阶段 2 由后续票开启）。

## 验收

- [x] 三类可执行动作生成正确草稿与 diff，与基线等价时返回 `NOOP_PATCH`
- [x] 权重未点名不改、0 权重拒绝、和不为 1 拒绝
- [x] 单次权重增量超 ±0.15 拒绝
- [x] `propose_strategy` 使用模板但不触发 active 安装
- [x] 编译过程不写 `strategy_config`（单测断言）
- [x] `ruff check` 与相关测试通过

## 验收记录（2026-12-12）

- `quant/strategy/factory.py` 新增 `factory_template_dict(name)`：按名深拷贝单个出厂配置字典，未知模板 `KeyError`；纯读取，不触发安装。
- 新模块 `quant/research_ai/compiler.py`：
  - `CompiledAction`：`action/status(compiled|noop|control)/trial_required/config/config_hash/resolved_config_hash/config_schema_version/defaulted_fields/removed_fields/applied_ops/normalized_fields/collateral_changes/warnings/diff/payload`，`to_dict()` 可 JSON 化直接落研究层。
  - `patch_config`：`resolve_config(base, ops)` 全量走 resolver（冻结/权限/schema/默认补全/可行性），`NOOP_PATCH` 转 `status="noop"`（`trial_required=False`），有变化时输出逐叶子 `diff`（数组整体替换）。
  - `propose_strategy`：`factory_template_dict` 深拷贝模板后叠加 `factors/selection/exit_rules`；组字段展开成叶子 `set`（如 `selection.top_n`），diff 逐字段对账且不越白名单；`baseline_version` 路径 `resolve_baseline` 取父版本；从不调用 `install_factory_configs`。
  - `adjust_weights`：只改点名因子，交给 resolver `apply_weight_deltas` 归一化（`sum=1`、未点名因子变化记入 `collateral_changes`）；`MAX_WEIGHT_DELTA=0.15` 单次、`MAX_CUMULATIVE_WEIGHT_DELTA=0.30` 累计硬上限，超限 `INVALID_VALUE` 并回传 `limit/cumulative`；0 权重由 resolver `WEIGHT_NON_POSITIVE` 拒绝。
  - `request_diagnostics/stop`：`status="control"`、不起 trial、原样带回 payload；`compile_control` 拒绝非控制动作。
  - `compile_action` 分派：因子类动作抛 `ActionError(ACTION_DISABLED)`；缺基线 `INVALID_VALUE`。
- 测试：`tests/test_research_compiler.py` 7 项（patch 草稿与 diff、等价 patch→NOOP、模板 propose 不安装且未知模板/缺库报错、权重归一化与 collateral、单次/累计上限边界、控制类动作与因子动作禁用、list 作为 diff 叶子）；autouse fixture 把 `save_strategy_config`/`install_factory_configs` 替换为抛错，单测断言编译过程零落库；与 `test_resolver/test_factor_dsl/test_research_parsing` 合计 38 项通过，`ruff check`/`ruff format --check` 通过。

## 延后说明

- 因子创建/修改/删除动作的编译在阶段 2 开启，届时复用票 104 的 DSL 编译产物。
