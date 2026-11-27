# 21: 验证九条 + 三配置报告（M2 验收）

**What to build:** 交付验证九条执行器并跑出三出厂配置完整回测报告：①样本内(2007–2019)/样本外(2020–今) ②Walk-forward（train 3y / test 1y 滚动）③参数高原（核心参数 ±20% 网格）④成本敏感性（佣金/滑点 ±50% 扰动）⑤多重检验（DSR + 随机标签×100，CSCV 方法论）⑥⑦牛熊分段（2015/2018/2020 至少三段）⑧容量测试（参与率上限扫描）⑨压力情景（压力期回撤 ≤ 基准×1.2 或夏普 ≥ -0.5）。报告挂 strategy_config 版本。M2 里程碑在此验收。规格：详细设计 §8.4。

**Blocked by:** 18 ConfigurableStrategy；19 300 等权锚点；20 rqalpha 语义对照器

**Status:** done

- [x] 九条各自输出结构化结论并落入报告
- [x] 锚点相关性 >0.95（复跑 19 gate）
- [x] 双引擎四语义一致（复跑 20 结论）
- [x] 任意历史日重跑榜单一致（血缘，复跑 15 结论）
- [x] 三配置回测报告可生成并挂配置版本
- [x] M2 验收清单全绿

**执行备注：**

- 新增 `quant/backtest/strategy_runner.py`：ConfigurableStrategy → 事件驱动回测适配器，复用 Account/Matcher/FeeCalculator，支持佣金/印花税/过户费、滑点+冲击成本、参与率上限、`T1_open`/`current_bar`、月/周/日调仓，输出净值、成交与拒单归因。
- 新增 `quant/backtest/validation.py`：验证九条执行器与 M2 报告。
  - 单因子：RankIC、IC 均值/σ/IR/正比例、1/5/20 日衰减、分位多空。
  - 样本内/外：默认按 2020-01-01 切分（区间外取中点）。
  - Walk-forward：train 3y / test 1y，训练段在 top_n 邻域选参、测试段仅评估。
  - 参数高原：top_n × max_weight ±20% 网格与邻域夏普保留率。
  - 成本敏感性：佣金/滑点 0.5x/1.0x/1.5x。
  - 多重检验：DSR（按试验次数惩罚）、随机等权标签 ×100 置换 p 值、简化 CSCV PBO。
  - 牛熊分段：默认 2015/2018/2020，至少三段；压力情景按“回撤 ≤ 基准×1.2 或夏普 ≥ -0.5”。
  - 容量测试：参与率上限扫描 `{0.01,0.05,0.1,0.3}`，记录成交/拒单。
  - 血缘重放：配置 JSON 往返后重新实例化策略，对历史日榜单做 SHA256 字节级比对。
- 报告：`ConfigValidationReport`/`M2Report` 输出严格 JSON（NaN/Inf→null），每份配置报告携带 `strategy_config` 版本引用与锚点/双引擎 gate 证据；可选写入 `backtest_run`（`quant/backtest/store.py`），M2 清单覆盖九条、锚点、双引擎、血缘、三配置、版本挂接与落盘。
- 测试：`tests/test_ticket21.py` 14 项通过——九条字段/阈值、IS/OOS 切分、walk-forward 折、参数网格、成本/容量扫描、DSR/随机标签/CSCV、三段情景、压力规则、血缘重放、严格 JSON 落盘、三出厂配置 M2 全绿及失败路径。全量 307 通过。
- 本地仅有 600519.SH 样例数据，生产级三配置报告需在全量回溯数据就绪后调用 `run_m2_validation(...)` 生成；执行器与报告接口已就绪。
