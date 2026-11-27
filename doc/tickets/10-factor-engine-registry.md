# 10: FactorEngine 抽象 + 函数式注册

**What to build:** 交付因子引擎抽象与注册机制：每个因子一个 Python 函数 + 注册装饰器（名称/类别/参数/默认预处理），注册即写 PG 注册表（func_name ↔ params ↔ preprocess ↔ version）；compute 对给定 universe×日期输出 date×symbol 截面值表（NaN 不填充）。策略与前端只认因子名，引擎实现可替换——为未来接 Qlib 同接口实现留位。规格：详细设计 §6.1。

**Blocked by:** 06 QueryAdapter 统一读库

**Status:** done

**实现摘要：**
- `quant/factor/engine.py` — FactorEngine Protocol（runtime_checkable）+ LocalFactorEngine 实现，动态加载因子函数
- `quant/factor/registry.py` — factor_registry PG 读写，注册/查询/版本自增/退役
- `quant/factor/preprocess.py` — 预处理流水线：winsorize（MAD 去极值）、zscore、neutralize_industry、neutralize_size
- `quant/factor/factors/` — 样例因子：momentum_20、ma_cross、rsi_14
- `register_factor_decorator` — 装饰器标注因子元数据，附加 `_factor_spec` 属性
- 13 项单测覆盖全部验收条件（含协议替换测试）

- [x] 注册样例因子后，PG 注册表可查（func_name/params/preprocess/version）
- [x] compute 输出 date×symbol 截面表，NaN 不填充
- [x] 同一输入两次计算结果一致
- [x] 因子定义变化时注册表版本自增
- [x] 协议测试：换一个同接口的引擎实现，注册与计算行为不变
