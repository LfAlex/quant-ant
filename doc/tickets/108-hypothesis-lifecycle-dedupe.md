# 108: 假设登记、证伪闭环与语义去重

**What to build:** 以假设为研究单位：先登记再验证，`verdict` 由服务端计算；`refuted` 也入库；同一假设两次被证伪后，等价形式不得再提交。

**Blocked by:** 105, 107

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计 4.10：

- 字段：`statement`、`expected_direction`、`expected_ic_range`、`falsify_if`、`test_plan`；
- 判定：`supported` / `refuted` / `inconclusive`，服务端计算，模型不能自填；
- `refuted` 两次以上，同一项目不允许等价形式再提交（规范化表达式 + 表述相似度）；
- 报告分开统计三类，不能只报尝试次数。

## 改动点

1. `research_ai/memory.py` 或独立 `hypothesis.py`：登记、验证、判定、查询。
2. 判定规则：方向、量级、分层单调、跨窗口稳定；样本不足/数据缺失 → `inconclusive`。
3. 去重：DSL 表达式规范化 + `statement` 相似度；两次 `refuted` 后等价提交返回 `HYPOTHESIS_REFUTED`。
4. 报告与诊断包只读判定结果；模型写入 `verdict` 的字段被拒绝。
5. 记忆检索遵守 `visible_as_of`，历史回放读不到未来结论。

## 验收

- [x] 假设必须先登记，未登记直接验证被拒
- [x] `verdict` 由服务端写入，模型/API 直写被拒
- [x] `refuted` 假设入库并带原因
- [x] 同一假设两次 `refuted` 后等价形式被拒
- [x] 报告分别给出 supported/refuted/inconclusive 数量
- [x] `visible_as_of` 过滤生效
- [x] 相关测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/research_ai/hypothesis.py`：
  - `register_hypothesis`：`statement` 非空且 ≤2000 字符，方向仅 `positive/negative/nonlinear`；`falsify_if` 非空，仅支持 `ic_median_max/ic_median_min/require_monotonic/min_windows_consistent`（未知键 `SCHEMA_INVALID`）；`expected_ic_range` 需 `-1<=low<high<=1`；`canonical_expression` 走票 104 DSL 校验（未知字段/算子等直接透传 DSL 错误码）并把 `canonical_expression/spec_hash` 固定进 `test_plan`（登记后不再变动）。
  - 判定：`verify_hypothesis` 只接受观测（样本数、IC 中位数、各窗口 IC、分层收益、数据不可用），`verdict` 由服务端按顺序计算——数据不可用/样本 <30/缺 IC → `inconclusive`；触及 `falsify_if` 或方向相反 → `refuted`；任一窗口方向相反 → `refuted`；量级低于预期下界或超出上界、分层不单调（未要求单调时）、跨窗口数量不足 → `inconclusive`；全部满足 → `supported`。观测中出现 `verdict/verdict_reason/closed_at/evidence_trial_ids` 或未知键一律拒绝（`VERDICT_FORBIDDEN`/`SCHEMA_INVALID`）。
  - 负结论入库：判定后写 `research_memory`（claim 含判定与原因，evidence 保存 hypothesis_id/verdict/reason/observation），`refuted` 可查原因；重复判定已关闭假设报 `HYPOTHESIS_CLOSED`，未登记报 `HYPOTHESIS_NOT_FOUND`。
  - 去重：同一项目内对已 `refuted` 假设做等价比对——`spec_hash`/规范化表达式相同，或规范化陈述相似度 ≥0.85（stdlib `SequenceMatcher`，可配置）；等价被证伪 ≥2 次时新提交报 `HYPOTHESIS_REFUTED` 并列出来源假设。
  - 截面：`list_memory` 按 `visible_as_of <= as_of` 过滤；`list_hypotheses` 排除截面后登记的假设，并把截面后才关闭的判定按 `pending` 呈现、清空证据；`hypothesis_report` 分开统计 supported/refuted/inconclusive/pending 并列出负结论原因。
- 测试：`tests/test_research_hypothesis.py` 9 项（未登记拒绝、supported 计算与记忆落库及重复判定拒绝、refuted 原因入库、模型自填 verdict 被拒、样本不足 inconclusive、陈述等价两次证伪后拦截、表达式等价两次证伪后拦截、`visible_as_of` 截面过滤、三类判定+待定统计）；`ruff check`/`ruff format --check` 通过。

## 延后说明

- 语义相似度阈值先按 0.85 初值，用历史假设校准后固化；当前为模块常量并允许调用方覆盖。
- 假设与动作/trial 的自动绑定（登记后由编排器串到 trial 与诊断包）在票 111/117；本票提供 `trial_id` 证据入口。
- 记忆撤回（`status='retracted'`）与发布后的结论修订在票 110；本票只写 active 记录。
