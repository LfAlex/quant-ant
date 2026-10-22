# 20: rqalpha 语义对照器

**What to build:** 交付 rqalpha 对照器（B1 决策：rqalpha 只做规则语义对照、不承载 T1_open）：自建 AbstractDataSource 把本地 PG/Parquet 日线喂给 rqalpha；同信号、同区间、同初始现金跑双引擎；断言四条行为语义一致——①涨停不可买 ②跌停不可卖 ③停牌不可交易 ④T+1 禁卖日一致；不断言逐笔盈亏。规避已知坑：rqalpha 不吃 benchmark（issue #917 混查），基准对齐由自研绩效模块负责。规格：详细设计 §8.2。

**Blocked by:** 17 事件循环引擎 + 绩效

**Status:** ready-for-agent

- [ ] 本地数据经 AbstractDataSource 喂入 rqalpha，完整区间可跑
- [ ] 四条行为语义断言全部通过（对照用例覆盖涨停/跌停/停牌/T+1 场景）
- [ ] rqalpha 不配置 benchmark；基准收益由自研模块计算
- [ ] 对照结果报告落盘（语义差异逐条列出或全绿）
