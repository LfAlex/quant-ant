# 20: rqalpha 语义对照器

**What to build:** 交付 rqalpha 对照器（B1 决策：rqalpha 只做规则语义对照、不承载 T1_open）：自建 AbstractDataSource 把本地 PG/Parquet 日线喂给 rqalpha；同信号、同区间、同初始现金跑双引擎；断言四条行为语义一致——①涨停不可买 ②跌停不可卖 ③停牌不可交易 ④T+1 禁卖日一致；不断言逐笔盈亏。规避已知坑：rqalpha 不吃 benchmark（issue #917 混查），基准对齐由自研绩效模块负责。规格：详细设计 §8.2。

**Blocked by:** 17 事件循环引擎 + 绩效

**Status:** done

- [x] 本地数据经 AbstractDataSource 喂入 rqalpha，完整区间可跑
- [x] 四条行为语义断言全部通过（对照用例覆盖涨停/跌停/停牌/T+1 场景）
- [x] rqalpha 不配置 benchmark；基准收益由自研模块计算
- [x] 对照结果报告落盘（语义差异逐条列出或全绿）

**执行备注：**

- 新增 `quant/backtest/rqalpha_parity.py`：`LocalBarDataSource(AbstractDataSource)` 用本地 DataFrame 构造 rqalpha 日线 bar 数组与 Instrument（含 `market_tplus=1`，否则 T+1 语义反转）；`run_parity()` 同信号/区间/初始现金双跑，校验涨停买入、跌停卖出、停牌、T+1 四类成交/拒单集合一致。
- rqalpha 侧以自定义 mod 注入数据源并监听 `EVENT.TRADE` 收集成交，配置零费率、`benchmark=None`；基准收益与信息比率由 `PerformanceCalculator` 计算后写入报告，规避 issue #917。
- 修复自研引擎既有缺陷：被 T+1 校验拒绝的订单不再记入成交列表（`quant/backtest/engine.py`）。
- 测试：`tests/test_ticket20.py` 10 项通过（四类语义、区间可跑、benchmark 归属、报告落盘、断言失败路径、数据源协议、代码映射与涨跌停价）。全量 293 通过，ruff/pyright 干净。
