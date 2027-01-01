# 122: 统计风险模型估计（暴露 / 协方差 / 特异风险 / 四项修正）

**What to build:** 按 Barra USE4 结构自建风险模型：10 个风格因子 + 行业 + 国家因子，横截面 WLS 估计暴露，EWMA 估计因子协方差与特异风险，并实现 Newey-West、特征值调整、贝叶斯收缩、波动率状态四项修正与偏差统计量验收。

**Blocked by:** 92, 96

**Status:** in-progress
**Triage:** in-progress

合成数据已验证估计和版本读写，历史样本外统计待验。 [验收记录](../local-validation-20261231.md)

## 背景

设计 13.1–13.6、《风险模型实施.md》：

- `r = Xf + u`，`Σ = XFX' + Δ`；
- 风格因子：Size、Beta、Momentum、Residual Volatility、Nonlinear Size、B/P、Liquidity、Earnings Yield、Growth、Leverage；
- 行业按中信/申万一级，哑变量并加约束避免共线；
- 去极值用 MAD + 正态得分；缺失值按规则填补并记 `imputed`；权重取 sqrt(自由流通市值)；
- 不足 24 个月标 `risk_model_degraded`，仅允许归因。

## 改动点

1. `quant/risk/model.py`：暴露矩阵 X、因子收益 f、协方差 F、特异风险 Δ；每日夜间重估。
2. 四项修正与偏差统计量（随机组合实际/预测波动应落在 0.90–1.10）。
3. `risk_model_version` / `risk_model_artifact` 写版本与产物哈希；快照引用版本，不读“最新模型”。
4. 行业分类改版视为新版本，不重写历史。
5. 冷启动降级标记与报告。

## 验收

- [ ] 偏差统计量在 0.90–1.10（随机 200 个组合）
- [x] 新股 Beta 用行业中位数，财务缺失按规则填补并记 `imputed`
- [ ] 四项修正开关可配，关掉后偏差统计量变差
- [x] 不足 24 个月标记 degraded，风险约束被拒
- [x] 版本与产物哈希可复现
- [x] 相关测试与 `ruff check` 通过

## 延后说明

- 风险约束、归因与残差 IC 在票 123；本票只产出模型与版本。
