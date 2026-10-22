# 07: 财务 PIT + 估值 + 申万行业

**What to build:** 接入财务三大报表（含公告日；PIT 可用日 = 公告日 + 1 交易日）、逐日估值序列（pe_ttm/pb：AkShare stock_value_em 与 baostock peTTM 双源合并，2018 前按回退规则标注来源）、申万行业历史映射（含生效日期，同股不同期可属不同行业）。此后任一历史日查询财务或行业归属，只能见到当时已公告的信息——治前视偏差的财务侧。规格：详细设计 §5.1/§5.3。

**Blocked by:** 06 QueryAdapter 统一读库

**Status:** ready-for-agent

- [ ] financial_report 含 announce_date 与 avail_date（=下一交易日），UNIQUE 约束生效
- [ ] PIT 视图：给定 pit_date 只返回 announce_date 早于它的最新一版；构造"公告前一日"样本断言不可见
- [ ] daily_valuation 覆盖 2018 至今；2018 前回退数据来源字段标注
- [ ] 申万行业映射含 effective_date，历史切换可追溯
- [ ] 增量更新：新财报公告后可自动补入（次日可用）
