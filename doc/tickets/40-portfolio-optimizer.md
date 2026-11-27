# 40: 组合优化（cvxpy）A/B

**What to build:** `quant/portfolio/optimizer.py`：均值方差 + 风险平价，含线性/二次交易成本；约束单票上限、行业偏离、换手。策略配置新增 `portfolio.optimizer = ic_weight | mean_variance | risk_parity`。回测支持 A/B 对比表（收益/波动/回撤/换手/成本）。仅在 A/B 报告人工确认后可切换。

**Blocked by:** 34

**Status:** done

- [x] cvxpy 为可选依赖，缺失时 ic_weight 正常工作
- [x] 三种优化器在同一输入下产出权重并满足约束
- [x] A/B 报告含成本与换手差异
- [x] 非法约束（单票>100%、行业和>1）明确报错
- [x] 单测：约束满足性 + 权重和=1

**执行备注：** 默认仍用 IC 加权，优化器不改变默认行为。

## 实现

| 模块 | 内容 |
|---|---|
| `quant/portfolio/optimizer.py` | `PortfolioConstraints`（单票/换手/行业上限与偏离/风险厌恶）、`solve_portfolio` 三种方法、`cvxpy_available` |
| `quant/strategy/config.py` | `PortfolioConfig`，`optimizer` 默认 `ic_weight`；`max_weight`/`turnover_cap` 缺省继承 `selection` |
| `quant/strategy/engine.py` | 选中 TopN 后调用优化器；注入个股收益面板供协方差估计；优化失败回退等权并记录 fallback |
| `quant/backtest/strategy_runner.py` | 用收盘价推导日收益并注入策略，回测期间不访问外部数据 |
| `quant/portfolio/ab.py` | 同输入依次回测三种优化器，输出收益/波动/回撤/夏普/换手/成本及相对基线差值 |
| `scripts/run_portfolio_ab.py` | 从 `strategy_config` 取最新版本，生成 A/B JSON 并打印对比表 |
| `pyproject.toml` | 可选 extra：`pip install -e '.[optimizer]'` 安装 cvxpy |

### 方法语义

- **ic_weight**：保持原等权 + 换手混合逻辑，默认路径行为完全不变；配置行业约束时才做最小二乘投影。
- **mean_variance**：`max μᵀw − λ/2·wᵀΣw`，μ 为当日截面分数标准化后乘 `0.002`（日频量纲），Σ 为回看窗口日收益协方差 + `1e-8` 岭项。
- **risk_parity**：对数障碍凸形式 `0.5·wᵀΣw − Σ b·log w`（不加 sum=1，KKT 严格等风险贡献），求解后归一化；若单票上限/行业/换手约束会绑定，再向可行域做最小二乘投影。
- 三方法统一约束：`sum(w)=1`、`w≥0`、`w≤max_weight`、可选的 `‖w−w_prev‖₁ ≤ 2·turnover_cap`、行业权重上限与行业偏离（基准为当日可选池行业等权分布）。
- 满仓可行性：均值方差/风险平价要求 `max_weight × n ≥ 1`，否则抛 `OptimizerError`；ic_weight 只投影不强制满仓。

### 回退策略

- cvxpy 缺失：ic_weight 无行业约束仍走原等权；带行业约束、均值方差、风险平价均回退等权，并在结果中记录 `fallback` 原因。
- 均值方差/风险平价缺收益面板（如回测首个调仓日）：回退等权，记录 `no_return_panel`。
- 求解失败：engine 捕获 `OptimizerError` 回退 ic_weight，不中断回测。

## 验证

- `tests/test_ticket40.py` **22 项通过**：非法约束报错、三种方法权重和=1 与约束满足、换手/行业/单票上限、cvxpy 缺失回退、缺收益回退、引擎集成、A/B 报告结构。
- 联合回归：`tests/test_ticket18.py tests/test_ticket21.py tests/test_ticket35.py` 75 项通过；全量 `pytest` 通过。
- `ruff check` 通过（E,F,W,I,UP,B,SIM）。

### 真实数据 A/B（2025-10-09 ~ 2026-10-30，月频，多因子综合v1 v3）

报告：`data/reports/ticket40/multi-factor-ab.json`

| 优化器 | 总收益 | 年化 | 波动 | 最大回撤 | 换手 | 成本(元) | Δ收益 | Δ换手 | Δ成本 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| ic_weight（基线） | -14.18% | -13.88% | 14.64% | -15.64% | 6.682 | 3,568 | — | — | — |
| mean_variance | -23.48% | -23.01% | 22.84% | -31.76% | 9.688 | 4,982 | -9.30pp | +3.006 | +1,414 |
| risk_parity | -11.68% | -11.42% | 12.09% | -14.45% | 8.520 | 4,538 | +2.51pp | +1.838 | +970 |

- 该区间三种方法均为负收益，risk_parity 回撤与波动最小，但换手和成本高于等权；均值方差在样本外波动放大。
- 首个月频调仓日无历史收益面板，均值方差/风险平价按设计回退等权（日志 `no_return_panel`），其余调仓日使用真实协方差。
- RPS 动量突破 v2 的 `max_weight=0.08` 在候选不足 13 只时无法满仓，三方法均回退等权；A/B 因此改用多因子综合v1。报告仍保留 `data/reports/ticket40/rps-momentum-ab.json` 作为回退行为证据。

**结论：** A/B 仅用于人工评估，未修改任何 `strategy_config` 的 optimizer；默认仍为 ic_weight。切换需人工确认后单独改配置并重跑验证九条。
