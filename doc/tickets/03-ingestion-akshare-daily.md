# 03: Ingestion 骨架 + AkShare 原始日线

**What to build:** 定义 IngestionAdapter 协议（fetch_daily/fetch_events/fetch_financials/fetch_calendar）并交付 AkShare 主源适配器：股票列表入 stock 表（symbol 统一 xxxxxx.SH/SZ/BJ 格式、含板块归类）、不复权日线 OHLCV 按年分区写 Parquet、支持全量与增量两种模式、含限流与退避重试。完成后本地库可回答"任意股票任意交易日的原始 OHLCV"——这是全系统唯一入库口径：只存不复权价。规格：详细设计 §5.1。

**Blocked by:** 02 PG schema + 市场规则 + 交易日历

**Status:** ready-for-agent

- [ ] IngestionAdapter 协议定义，可用 mock 驱动单测
- [ ] 股票列表落 stock 表，symbol 格式与板块归类正确（含北交所）
- [ ] 600519 全历史（2007 起）不复权日线落 Parquet 年分区；再次运行仅增量补新交易日
- [ ] 抽样 5 个交易日 OHLCV 与东方财富网页可人工核对一致
- [ ] 接口失败自动重试（退避）；拉取过程有结构化日志与失败清单
