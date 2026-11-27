# 06: QueryAdapter 统一读库

**What to build:** 交付全系统唯一读库入口：get_price（运行时复权 qfq/hfq/不复权）、get_financial（PIT 视图）、get_factor（读因子值），底层 PG + Parquet/DuckDB。策略/因子/回测一律经此层取数；回测期间禁止返源拉数、禁止实时外网补数（离线补数仅限 ingestion）。这是"回测与实盘同源"的落点。规格：详细设计 §2.2/§5。

**Blocked by:** 05 复权引擎

**Status:** accepted（全部验收通过）

- [x] get_price(symbols, start, end, adjust) 输出与复权引擎直接输出一致
- [x] 全市场一年日线批量读取性能可接受（DuckDB/Polars，秒级）
- [x] 读库路径零第三方行情 API 调用（代码审查+断网测试）
- [x] get_financial/get_factor 接口就绪（数据分别由 07/12 填充）
- [x] 边界测试通过：停牌日、除权日、区间端点、单票/多票

**执行备注：**
- QueryAdapter Protocol：@runtime_checkable，三方法接口（get_price/get_financial/get_factor）
- LocalQueryAdapter：PG + Parquet 实现，集成 AdjustmentEngine 支持 qfq/hfq/raw
- BatchQueryAdapter：DuckDB 批量查询优化，hive_partitioning 直接读 Parquet
- 读库路径零外网调用：仅读取本地 Parquet + PG，无 akshare/baostock 调用
- 边界场景：停牌日（数据缺失）不报错、除权日复权连续性、区间端点过滤、单票/多票
- 50/50 测试通过，ruff lint 通过，pyright 0 error
