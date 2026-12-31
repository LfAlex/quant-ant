# 97: 统计公共模块（PSR/DSR/PBO/置换检验唯一实现）

**What to build:** 抽出 `quant/backtest/multiple_testing.py`，给出 PSR、DSR、CSCV-PBO、置换检验的唯一实现；旧 `calculate_dsr` 与 `validation.py` 改为委托，禁止两套公式并存。

**Blocked by:** —

**Status:** done（2026-12-12）
**Triage:** done

## 背景

- 现有 DSR 是简化实现（`quant/backtest/performance.py:227`），`validation.py:509` 有 `_pbo_cscv`，置换检验在 `:932`，试验计数与 DSR 门禁在 `:1000`。
- 设计文档 5.2 要求：保存原始日收益、n、偏度、峰度、频率、年化因子与试验 Sharpe 分布；相关性高时同时报告 `N_trial` 与 `N_eff`。
- 分母非正、样本不足返回“不可判定”，不当通过、不填 0。

## 改动点

1. 新模块实现：
   - `psr(returns, sr_star)`：按 5.2 公式，使用未年化日收益；返回值与可判定状态；
   - `dsr(returns, trial_sharpes)`：两种试验计数口径；
   - `pbo(returns_matrix)`：复用并提升 `_pbo_cscv`，补时间块、最小候选数、随机种子；
   - `permutation_test(...)`：保持策略/成本/股票池不变，只置换前瞻标签或收益结构。
2. `PerformanceCalculator.calculate_dsr` 保留旧签名，内部委托新模块；`validation.py` 的试验口径与门禁切到新模块，报告字段名不变。
3. 数值 fixture：手算 PSR、偏度/峰度、`n<30`、零波动、非法输入、相关试验下 DSR 不更宽松。
4. 代末统一用最终 `N_trial` 重排候选，避免先跑候选占便宜。

## 验收

- [x] 手算 PSR fixture 与实现一致（容差 1e-9）
- [x] `n<30`、零波动、分母非正返回 indeterminate，不是 0/1
- [x] 试验数增加时 DSR 不上升
- [x] 旧 `calculate_dsr` 签名可用，调用方无需改字段名
- [x] 代码库中只有一份 PSR/DSR/PBO 公式（grep 验证）
- [x] `pytest` 相关统计测试与现有回测测试全绿
- [x] `ruff check` 通过

## 验收记录（2026-12-12）

- 新模块 `quant/backtest/multiple_testing.py`：`psr` / `psr_from_moments`、`dsr`、`pbo`、`permutation_test`、`sample_sharpe`、`expected_max_sharpe` 与 `StatResult`；不可判定统一返回 `value=None` 并附原因。
- PSR：按设计 5.2 公式使用未年化日收益，偏度为样本偏度、峰度为 Pearson 峰度；`n<30`、零波动（含浮点近似常量）、分母非正均 indeterminate。
- DSR：试验分布优先取实际候选 Sharpe 的样本标准差；主结果固定用保守 `N_trial`，提供试验收益矩阵时额外输出 `N_eff` 与 `dsr_n_eff`，相关性高时主结果不放宽。
- PBO：从 `validation._pbo_cscv` 提升为公共 API，保留时间块、候选数下限、最大切分采样、随机种子与 purge/embargo 参数；`_pbo_cscv` 仅保留委托包装。
- 置换检验：`labels` 模式逐日打乱前瞻收益标签，复用原持仓权重并扣除原策略逐日成本拖累；`blocks` 模式做循环块置换。`validation._check_multiple_testing` 已从“随机抽股票”切到标签置换，报告字段名不变并新增 `n_eff`、`dsr_n_eff`。
- 兼容：`PerformanceCalculator.calculate_dsr` 签名不变，内部委托 `legacy_deflated_sharpe`；回测执行链改为用日收益调用新 `dsr`，不可判定写 `null` 而非 0。
- 测试：新增 `tests/test_multiple_testing.py` 11 项，覆盖手算 PSR、样本不足/零波动/分母非正/非法输入、DSR 随试验数单调、相关试验 `N_eff`、CSCV PBO、标签置换与块置换。相关回测/统计测试全绿；全量 Python 测试 2219 passed。
- grep 核验：`norm.cdf`、`expected_max_sharpe`、CSCV 过拟合计数只存在于 `multiple_testing.py`。
