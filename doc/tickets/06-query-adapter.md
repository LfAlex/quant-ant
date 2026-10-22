# 06: QueryAdapter 统一读库

**What to build:** 交付全系统唯一读库入口：get_price（运行时复权 qfq/hfq/不复权）、get_financial（PIT 视图）、get_factor（读因子值），底层 PG + Parquet/DuckDB。策略/因子/回测一律经此层取数；回测期间禁止返源拉数、禁止实时外网补数（离线补数仅限 ingestion）。这是"回测与实盘同源"的落点。规格：详细设计 §2.2/§5。

**Blocked by:** 05 复权引擎

**Status:** ready-for-agent

- [ ] get_price(symbols, start, end, adjust) 输出与复权引擎直接输出一致
- [ ] 全市场一年日线批量读取性能可接受（DuckDB/Polars，秒级）
- [ ] 读库路径零第三方行情 API 调用（代码审查+断网测试）
- [ ] get_financial/get_factor 接口就绪（数据分别由 07/12 填充）
- [ ] 边界测试通过：停牌日、除权日、区间端点、单票/多票
