# 10: FactorEngine 抽象 + 函数式注册

**What to build:** 交付因子引擎抽象与注册机制：每个因子一个 Python 函数 + 注册装饰器（名称/类别/参数/默认预处理），注册即写 PG 注册表（func_name ↔ params ↔ preprocess ↔ version）；compute 对给定 universe×日期输出 date×symbol 截面值表（NaN 不填充）。策略与前端只认因子名，引擎实现可替换——为未来接 Qlib 同接口实现留位。规格：详细设计 §6.1。

**Blocked by:** 06 QueryAdapter 统一读库

**Status:** ready-for-agent

- [ ] 注册样例因子后，PG 注册表可查（func_name/params/preprocess/version）
- [ ] compute 输出 date×symbol 截面表，NaN 不填充
- [ ] 同一输入两次计算结果一致
- [ ] 因子定义变化时注册表版本自增
- [ ] 协议测试：换一个同接口的引擎实现，注册与计算行为不变
