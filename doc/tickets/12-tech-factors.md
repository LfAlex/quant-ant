# 12: 量价技术因子 ×5 + 因子值存储

**What to build:** 实现 5 个量价技术因子：momentum_20、ma_cross、rsi_14（Wilder 口径，输出 (RSI-50)/50）、volume_ratio_5、turnover_5d；交付因子值 Parquet 分区存储（factor_id/日期分区，DuckDB 可查）与增量重算（只影响新交易日，历史值不变）。每因子附黄金值测试（人工可复核的样本计算 assert）。公式与 preprocess 默认值以详细设计 §6.2 为准。

**Blocked by:** 11 预处理流水线

**Status:** ready-for-agent

- [ ] 5 因子注册可算，公式与详细设计 §6.2 一致
- [ ] 黄金值测试：每因子 ≥3 个手工可复核样本
- [ ] 因子值 Parquet 分区写入，DuckDB 查询可用
- [ ] 增量重算只影响新交易日，历史值不变
- [ ] 任一历史日因子值重算与首次计算一致
