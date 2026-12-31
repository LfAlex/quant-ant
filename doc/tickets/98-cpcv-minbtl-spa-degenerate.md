# 98: CPCV、MinBTL、SPA 与退化检测

**What to build:** 在公共统计模块中补齐 CPCV 多路径、MinBTL 样本长度、SPA/Reality Check 与退化检测，让“显著”有样本路径依据，并挡住假 alpha。

**Blocked by:** 97

**Status:** done（2026-12-12）
**Triage:** done

## 背景

设计文档 5.8、5.5、12.3：

- 单条 walk-forward 的 Sharpe 是点估计，无法回答“换切分是否成立”；
- MinBTL 能在项目创建时回答“样本够不够”；
- 多族挑选需要 SPA 判断最优者是否真的优于基准；
- 退化检测：持仓塌缩、空仓率过高、单票/单日贡献集中、换手为 0 或异常，一律拒发布。

## 改动点

1. CPCV：时间切块 + purge/embargo，默认 6 块、最多 20 条路径（超出按预登记采样并标注）；输出 OOS Sharpe 分布（中位数、5%/95% 分位、正比例），DSR 输入改用该分布的 n 与方差。
2. MinBTL：`E[max SR] ≈ sqrt(2 ln N / T)` 及反解最小样本长度；项目创建时计算并写入报告。
3. SPA / White's Reality Check：对全部候选做 bootstrap，输出“最佳策略显著优于基准”的 p 值；不显著不可发布。
4. 退化检测函数：持仓数下限、空仓率上限、单票贡献、单日收益集中、换手上下限；返回 `DEGENERATE` 明细。
5. 全部函数进 `multiple_testing.py`，不另起一套。

## 验收

- [x] CPCV 在合成数据上产出多条路径，路径数上限与抽样标记正确
- [x] DSR 用 CPCV 分布计算，与单点输入结果不同且方向可解释
- [x] MinBTL 对“6 年 + 200 次试验”给出不可达结论
- [x] 纯噪声候选矩阵 SPA 不显著；稳定候选 + 噪声矩阵按预期
- [x] 空仓 80%、单票贡献 50%、换手 0 被 `DEGENERATE` 拒绝，正常策略不误杀
- [x] 统计测试与 `ruff check` 通过

## 验收记录（2026-12-12）

- CPCV：`cpcv()` 默认 6 块、最多 20 条路径，超出上限按种子采样并标记 `sampled_paths`；支持 purge/embargo，输出 OOS Sharpe 的中位数、均值、标准差、5%/95% 分位与正比例，同时保留每条路径收益供 DSR 计算 `N_eff`。
- DSR：`_check_multiple_testing` 改为用 CPCV 路径分布（路径数与 Sharpe 方差）调用公共 `dsr`，不再只靠人为 `N_trial`；报告保留候选试验数与 CPCV 路径数两套口径。
- MinBTL：`minbtl()` 按 `T ≥ 2 ln N / SR*²` 反解所需样本长度，并给出观测样本下的最大可信 Sharpe 与 `sufficient`；6 年 + 200 次试验对 1.0 年化 Sharpe 判为不可达。
- SPA：`spa_test()` 实现 White's Reality Check，对全部候选做区组 bootstrap 并输出最佳候选相对基准的 p 值；纯噪声不显著，稳定候选显著。
- 退化检测：`detect_degenerate()` 检查空仓率、持仓中位数、单票贡献、单日贡献与换手上/下限，返回 `DEGENERATE` 明细与规则阈值；正常组合不误杀。
- 测试：新增 `tests/test_multiple_testing_advanced.py` 6 项，覆盖 CPCV 路径/抽样、CPCV DSR、MinBTL、SPA 噪声与强信号、退化拒绝与正常放行。全量 Python 测试 2225 passed；`ruff check` 通过。
