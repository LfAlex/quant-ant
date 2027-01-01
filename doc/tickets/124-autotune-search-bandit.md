# 124: 自动调参（贝叶斯优化 + bandit 权重）

**What to build:** 两层自动调参：超参搜索用 Optuna（TPE + MedianPruner），搜索空间预登记且运行中不可扩；多因子/多策略权重用 EXP3 或 Thompson，带换手惩罚，输出 `weighting='bandit'` 的正常配置走发布流程。

**Blocked by:** 109

**Status:** in-progress
**Triage:** in-progress

已验证搜索冻结、评估计数、预算、中间值剪枝及普通试验链路。新搜索使用既有比较公式的绝对分，尚未找到 §5.4 的原始定义供核对。[验收记录](../local-validation-20261231.md)

## 背景

设计 14.1–14.3：

- 一次回测 = 一个 episode；RL 做超参搜索不划算；
- 目标函数用 5.4 的 R，不用裸 Sharpe；
- 每次评估走正常 trial 链路并计入 `N_trial`；
- 连续 20 次无改善早停；不许看结果改边界。

## 改动点

1. `quant/research_ai/autotune.py` 或独立模块：搜索空间登记（参数名/上下界/类型）、Optuna 研究、pruner、早停。
2. bandit：EXP3/Thompson 实现、换手惩罚、权重变化上限；输出 `StrategyConfig(weighting='bandit')`。
3. API：`POST /api/lab/autotune/search`、`GET /api/lab/autotune/{id}`。
4. 搜索空间冻结：运行中扩大返回 `SEARCH_SPACE_FROZEN`。
5. 有效试验数与预算记账。

## 验收

- [x] 搜索空间预登记后不可扩
- [x] 每次评估都增 `N_trial` 并走正常 trial 链路
- [x] 早停与预算触顶行为正确
- [x] bandit 单次调权超限被拒，权重和归一
- [x] bandit 输出走正常发布，不搞特批
- [x] 相关测试与 `ruff check` 通过

## 延后说明

- 轻量 RL 在票 125；本票不做序列决策。
