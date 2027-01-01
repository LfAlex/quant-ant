# 123: 风险模型三用途（归因 / 残差 IC / 风险约束）

**What to build:** 把风险模型接入三个用途：组合收益归因（风格/行业/特质）、因子残差 IC（对 X 回归后计算）、组合优化风险约束；归因与残差 IC 先上线，风险约束需模型不降级。

**Blocked by:** 122

**Status:** in-progress
**Triage:** in-progress

已有逐日与区间归因 API、发布页报告与优化器约束，未完成一年样本外校准。 [验收记录](../local-validation-20261231.md)

## 背景

设计 13.4、13.7：

- 风险约束：`w'Σw <= σ_target²` 与 `|X'w| <= b`，替代只有行业上限的粗约束；
- 归因：风格贡献 + 行业贡献 + 特质收益，残差不超过总波动的 30%；
- 残差 IC：新因子若只是市值/动量代理，残差 IC 会显著下降；
- 与 `PortfolioConfig.optimizer` 关系：`risk_aversion` 与 `sigma_target` 二选一。

## 改动点

1. 归因报告：逐日/区间分解，发布报告增加一页。
2. 残差 IC：对 X 回归取残差后计算；报告新因子与旧因子。
3. 优化器：`optimizer.risk_model` 选项；风险约束与风格暴露上限；降级时拒绝风险约束（`RISK_MODEL_DEGRADED`）。
4. API：`GET /api/lab/risk-model`、`GET /api/lab/risk-model/{version}/attribution`。
5. 快照与回测按版本取模型。

## 验收

- [ ] 归因三段之和≈总收益，残差项 < 30% 波动
- [ ] 预测 TE 与实现 TE 比值在 0.8–1.2（至少 12 个月样本外）
- [x] 残差 IC 对市值代理因子显著下降
- [x] degraded 时风险约束被拒
- [x] `risk_aversion` 与 `sigma_target` 不能并存
- [x] API 与报告可查，`ruff check` 通过

## 延后说明

- 风险约束默认关闭，需票 122 的偏差统计量达标后由配置开启。
