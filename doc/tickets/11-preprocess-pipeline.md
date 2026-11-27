# 11: 预处理流水线

**What to build:** 交付因子预处理流水线：去极值（MAD 或 1%-99% winsorize）→ 截面标准化（zscore）→ 市值/申万行业中性化（线性回归取残差）；步骤可配置组合；参数计入因子版本血缘；NaN 策略明确（截面排名置中位、登记在元数据）。规格：详细设计 §6.3。

**Blocked by:** 07 财务 PIT + 估值 + 申万行业；10 FactorEngine 抽象 + 函数式注册

**Status:** done

**实现摘要：**
- `quant/factor/preprocess.py` — 完整预处理流水线：winsorize（MAD 去极值）、zscore、fill_nan_median、neutralize_industry、neutralize_size
- 边界情形处理：全 NaN 直通、单值截面（std=0）填 0、不足 3 只股票跳过、单票行业跳过
- NaN 策略：`fill_nan_median` 截面中位数填充
- 步骤可配置组合，空 pipeline 直通
- 参数写入 FactorSpec 元数据（winsorize_n_std 等）
- 17 项测试覆盖全部验收条件（含中性化回归系数≈0 断言）

- [x] winsorize 后截面无超限极值；zscore 后均值≈0、标准差≈1
- [x] 中性化后因子值对行业哑变量/市值回归系数≈0（抽样断言）
- [x] 步骤可配置：未启用的步骤直通
- [x] 参数（阈值/分位/是否中性化）写入因子元数据
- [x] 全 NaN 截面、单票行业等边界情形行为确定且有测试
