# 104: 因子 DSL（AST、白名单、静态校验、lookback）

**What to build:** 实现受限因子表达式 DSL：声明式 AST、字段与算子白名单、静态校验与保守回看窗口计算，拒绝动态 import、SQL、Shell 与 `eval`。

**Blocked by:** 101

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计文档 4.x 与《因子请求与解析.md》；参考实现 `../../../doc/quant/AI策略协作设计/impl/dsl.py`（stdlib，27 个测试通过）：

- 只允许白名单节点与算子；
- 节点数、深度、回看窗口有硬上限；
- `ast_lookback` 必须保守（宁可多回看，不能少）；
- 除零、未注册字段、非法参数在静态阶段就拒绝。

## 改动点

1. `quant/factor/dsl.py`：AST 数据类、词法/语法解析、白名单校验、类型检查、lookback 计算、编译为可执行表达式。
2. 字段白名单来自因子注册与行情/财务可用列；未知字段 `UNKNOWN_FIELD`。
3. 拒绝动态 import、属性访问逃逸、函数调用逃逸、下划线私有名、SQL 字符串。
4. 限制：最大节点数、最大深度、最大回看窗口、最大参数数。
5. 编译产物可序列化、可哈希，供 `spec_hash` 使用。

## 验收

- [x] 未注册字段、未知算子、超限节点/深度/窗口均被拒
- [x] 除零与非法类型在静态阶段报错
- [x] `eval` 注入、属性逃逸、import 注入全部拒绝并留痕
- [x] `ast_lookback` 对嵌套窗口取保守上界
- [x] 同一表达式规范化后哈希稳定
- [x] 移植参考实现的单元测试并全绿
- [x] `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/factor/dsl.py`（纯 AST，不解析字符串表达式，无 `eval/exec/import`）：
  - 节点形态 `{"field": ...}` / `{"op": ..., "args": [...]}`；`parse_expression` 同时接受 JSON 文本与映射，拒绝重复键、`NaN/Infinity`、非对象顶层与不可序列化取值（`SCHEMA_INVALID`）。
  - 字段白名单：`FIELD_SOURCES` 登记 19 个行情/财务面板（open/high/low/close、raw_*、volume/amount/turnover、pe_ttm/pb/roe/profit_yoy、circ_mv/margin_bal/lhb_net/main_net_flow），`validate_ast(fields=...)` 可并入因子注册字段；未登记报 `FIELD_UNKNOWN`。字段名须匹配 `^[a-z][a-z0-9_]*$`，`__class__`、`close.drop(...)`、`close.__dict__`、含分号/空格的 SQL 片段、大写与数字开头一律 `INVALID_VALUE`。
  - 键名黑名单 `FORBIDDEN_KEYS`（code/expr/import/__import__/__class__/__globals__/__builtins__/path/eval/exec/system/lambda）先于结构校验命中 `DSL_FORBIDDEN_KEY`；算子节点多余键、缺 op、参数非节点分别报 `SCHEMA_INVALID`。
  - 算子白名单 24 个（与参考实现一致），未知/未开放报 `OP_UNKNOWN`，参数个数不符 `OP_ARITY`；`div` 第二参数为常量 0（0 或 0.0）在类型检查前报 `DSL_DIV_ZERO`；`winsorize.k` 限 1–5，窗口限 2–250 且接受 30.0 写法，布尔/字符串/小数窗口 `INVALID_VALUE`。
  - 硬上限：节点 64（`DSL_TOO_LARGE`）、深度 8（`DSL_TOO_DEEP`）、窗口数 8（`DSL_TOO_MANY_WINDOWS`）、单算子参数数 3。
  - 保守回看：嵌套取 `max(子回看) + w - 1`；`ts_delay/ts_delta/ts_pct_change` 额外多算 1 天（`+w`），嵌套 `ts_mean(ts_std(close,20),60)` 得 79；`rank/zscore/winsorize` 不增加回看。
  - `canonical` 归一键序与整值浮点（30 与 30.0 同串），`spec_hash = sha256({version, ast})`；`CompiledExpression` 暴露 ast/canonical/spec_hash/stats 与 `to_dict()`，可直接落库。
  - `compile_expression` 编译为 pandas 面板可执行函数，24 个算子全部实现（rolling 统计、shift/diff/pct_change、decay_linear、ts_rank、ts_corr/ts_cov、截面 rank/zscore/winsorize、行业中性化、四则/一元运算）；`evaluate(frames, industry=...)`，缺面板报 `FIELD_UNKNOWN`，行业中性化缺映射或标的不全报 `INVALID_VALUE`；`frames_from_factor_data` 按 `FIELD_SOURCES` 从 `FactorData` 取面板（鸭子类型，避免循环依赖）。
  - 错误码：DSL 字段错误沿用《因子请求与解析》§4 与参考实现的 `FIELD_UNKNOWN`（票面 `UNKNOWN_FIELD` 是配置 schema 口径）；全部 DSL 错误可重试（回传模型定向修复），与错误码表的“可重试”列一致。
- 测试：新增 `tests/test_factor_dsl.py` 10 项，覆盖参考用例（深度 10→`DSL_TOO_DEEP`、窗口 300→`DSL_BAD_WINDOW`、未注册字段、嵌套回看 79、30 与 30.0 同哈希）、节点/窗口上限、注入与 SQL 字符串拒绝、除零、canonical 稳定性、各算子数值与行业中性化；`ruff check` 与 `ruff format --check` 通过；全量 Python 测试 2283 passed。

## 延后说明

- 名称归一（`ai_<slug>_<hash8>`）与动作信封在票 105；本票只产出 `spec_hash`。
- 注册为正式因子、参数审计与版本登记在票 106/109；本票的 `CompiledExpression` 是它们可直接消费的编译产物。
