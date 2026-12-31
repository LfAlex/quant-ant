# 105: 动作信封、响应解析与 Schema 校验

**What to build:** 定义研究动作协议的信封、8 类动作枚举与响应解析：提取、解码、Schema 校验、语义校验、归一化与 `spec_hash`；阶段 1 只启用 5 类动作。

**Blocked by:** 101

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计文档 4.x 动作协议、`../../../doc/quant/AI策略协作设计/因子请求与解析.md`、参考实现 `../../../doc/quant/AI策略协作设计/impl/errors.py`、`impl/parsing.py`：

- 三个关键决策：截断 JSON 与坏 JSON 区分；不把单引号“修正”成 JSON；哈希只算规范化载荷。
- 动作：`propose_factor` / `mutate_factor` / `propose_strategy` / `adjust_weights` / `patch_config` / `drop_factor` / `request_diagnostics` / `stop`。
- 阶段 1（无模型闭环）只启用 `patch_config`、`propose_strategy`、`adjust_weights`、`request_diagnostics`、`stop`；因子类动作返回 `ACTION_DISABLED`，等阶段 2 再开。

## 改动点

1. `research_ai/actions.py`：Pydantic 请求/响应模型、动作枚举、信封字段（campaign_id、generation、idempotency_key、action）。
2. `research_ai/parsing.py`：提取代码块/纯 JSON、截断检测、Schema 校验、语义校验、规范化、`spec_hash`；错误码映射。
3. 限制：响应字节、JSON 深度、动作参数数量；超限拒绝并记录。
4. 阶段开关：未启用动作返回 `ACTION_DISABLED`，不进入编排。
5. 移植参考实现的解析测试，并补服务端语义校验用例。

## 验收

- [x] 截断 JSON 与坏 JSON 返回不同错误码
- [x] 单引号伪 JSON 不被静默修正
- [x] 未知动作/未知字段/深层嵌套被拒
- [x] 同一载荷不同空白/键序得到同一 `spec_hash`
- [x] 阶段 1 五类动作可解析，因子类动作返回 `ACTION_DISABLED`
- [x] 参考实现测试全部移植并通过
- [x] `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/research_ai/errors.py`：`Code`（StrEnum，覆盖输出/结构/权限/DSL/语义 23 个码）、`NON_RETRYABLE`（越权、冻结、重复因子、数据不足、动作未启用、信封不一致）、`ActionError(code, path, detail, retryable)` 与 `to_feedback()`。
- 新模块 `quant/research_ai/actions.py`：
  - `ActionName` 8 类动作；`STAGE1_ENABLED_ACTIONS` 只放 `patch_config/propose_strategy/adjust_weights/request_diagnostics/stop`。
  - `ResearchAction`：模型输出信封 `schema_version/action/payload/reason`，`extra=forbid` + `strict=True`，多一个 `campaign_id` 即 `UNKNOWN_FIELD`；`ActionEnvelope` 增加服务端 `campaign_id/generation_id/parent_trial_id/idempotency_key`，`check_envelope` 不一致报 `ENVELOPE_MISMATCH`。
  - 八类 payload 独立 pydantic 模型（strict/extra=forbid）：`patch_config.ops ≤ 64`、`adjust_weights.weight_deltas ≤ 64`（拒绝布尔/字符串/非有限数）、`request_diagnostics.metric_names ≤ 32`、`stop.unresolved ≤ 50`、`propose_strategy` 必须给 `template` 或 `baseline_version`。
  - `ActionReceipt` 与解析步骤一一对应，预留 `campaign_id/generation_id/idempotency_key` 槽位供编排器回填。
- 新模块 `quant/research_ai/parsing.py`：
  - 提取 `fence/whole/braces`；严格解码拒绝 `NaN/Infinity` 与重复键；失败先按括号不平衡判 `OUTPUT_TRUNCATED`，再尝试宽松修复——只修中文标点与尾逗号，**不改单引号**，仍失败为 `OUTPUT_NOT_JSON`。
  - 限制：响应 128 KiB（`OUTPUT_TOO_LARGE`）、JSON 嵌套深度 32（`SCHEMA_INVALID`）、ops/deltas/metrics 数量由 payload 模型限制（`INVALID_VALUE`）。
  - Pydantic 错误映射：`extra_forbidden→UNKNOWN_FIELD`、`missing/顶层类型错→SCHEMA_INVALID`、其余→`INVALID_VALUE`，路径拼到 `payload.ops.0.value` 级别。
  - 阶段门在语义校验之前：未启用动作直接 `ACTION_DISABLED`（不可重试），即使 DSL 非法也不进入语义。
  - 语义：`patch_config` 冻结区先于白名单（`backtest.*`/`name` → `FIELD_FROZEN`，非白名单 → `FIELD_FORBIDDEN`，set 缺 value → `SCHEMA_INVALID`）；`adjust_weights` 校验因子存在与归一后 >0；因子类动作接 `quant.factor.dsl.validate_ast`，`DATA_INSUFFICIENT/DUPLICATE_FACTOR/HYPOTHESIS_UNFALSIFIABLE` 与参考一致。
  - 归一化：因子名 `ai_<slug>_<hash8>`、权重 round(6) 并给 `before/after`、patch path strip、reason 超 2000 截断并置 `reason_truncated`；`spec_hash` 只算规范化载荷（排除 `_` 前缀与 before/after）。
- 测试：新增 `tests/test_research_parsing.py` 11 项，移植参考实现 21 条用例（提取三种方式、尾逗号/中文标点修复、单引号/NaN/重复键/截断、信封多字段、冻结区、深嵌套、DSL 深度/窗口/字段、重复因子、不可证伪、权重未知/非正、幂等哈希、30 与 30.0 同哈希、嵌套回看 79、数据不足），并补阶段开关、响应字节/深度/数量上限、服务端信封一致性与 reason 截断；与 `test_factor_dsl.py` 合计 21 项通过，`ruff check` 与 `ruff format --check` 通过；全量 Python 测试 2283 passed。

## 延后说明

- `propose_strategy` 的配置补全与跨字段校验在票 106；本票只保证结构可解析、可哈希。
- 动作落库、幂等键复用与预算预占在票 107 的编排器；本票输出 `ActionReceipt` 与 `spec_hash`。
