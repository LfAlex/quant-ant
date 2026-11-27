# 03: Ingestion 骨架 + AkShare 原始日线

**What to build:** 定义 IngestionAdapter 协议（fetch_daily/fetch_events/fetch_financials/fetch_calendar）并交付 AkShare 主源适配器：股票列表入 stock 表（symbol 统一 xxxxxx.SH/SZ/BJ 格式、含板块归类）、不复权日线 OHLCV 按年分区写 Parquet、支持全量与增量两种模式、含限流与退避重试。完成后本地库可回答"任意股票任意交易日的原始 OHLCV"——这是全系统唯一入库口径：只存不复权价。规格：详细设计 §5.1。

**Blocked by:** 02 PG schema + 市场规则 + 交易日历

**Status:** accepted（全部验收通过）

- [x] IngestionAdapter 协议定义，可用 mock 驱动单测
- [x] 股票列表落 stock 表，symbol 格式与板块归类正确（含北交所）
- [x] 600519 全历史（2007 起）不复权日线落 Parquet 年分区；再次运行仅增量补新交易日
- [x] 抽样 5 个交易日 OHLCV 与东方财富网页可人工核对一致
- [x] 接口失败自动重试（退避）；拉取过程有结构化日志与失败清单

**执行备注：**
- 2026-10-22 实际运行：stock_zh_a_hist 端点被封锁，切换至 stock_zh_a_daily（commit 待补）
- 5577 只股票列表入 stock 表（SH 2318 / SZ 2907 / BJ 352）
- 600519.SH 全历史 4797 行（2007-01-04 ~ 2026-10-22），20 个年分区
- 增量模式验证通过：重叠 7 日重拉 + 去重合并
- 衍生字段（amplitude/pct_change/change）由 _normalize_daily 计算
