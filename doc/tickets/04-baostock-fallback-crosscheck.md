# 04: baostock 补源 + 双源切换 + 交叉校验

**What to build:** 交付 baostock 补源适配器（不复权日线 adjustflag=3、逐日 tradestatus/isST 状态）与主备编排：AkShare 失败自动切换 baostock 并记录切换日志；baostock 全市场增量用多进程并行（每 worker 独立 login，无登录态串扰）；双源对不复权价抽样交叉校验，OHLC 差异>0.5% 或成交量差异>5% 进人工审核队列。多进程写法可参考 Sequoia-X 实测（8 进程全市场约 2–3 分钟）。规格：详细设计 §5.1/§5.6。

**Blocked by:** 03 Ingestion 骨架 + AkShare 原始日线

**Status:** ready-for-agent

- [ ] baostock 适配器输出与主源同构（不复权 OHLCV + tradestatus/isST）
- [ ] 人为禁用主源后，编排自动切换补源并留下切换日志
- [ ] 多进程增量更新全市场日线成功，无重复/丢行
- [ ] 构造差异样本可触发审核队列；对账报告落盘（symbol×日期、差异量级）
- [ ] 关键字段的源别名不一致有显式映射与校验，不静默错列
