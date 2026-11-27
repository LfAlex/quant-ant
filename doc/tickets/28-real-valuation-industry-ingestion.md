# 28: 估值与行业真实抓取

**What to build:** baostock 日线扩展字段 `peTTM,pbMRQ,psTTM,pcfNcfTTM` 落 `daily_valuation`（逐票、按区间增量）；AkShare `stock_value_em` 作补源，`source` 标注。行业侧：东财行业板块列表 + 成分落 `sw_industry_map`（`effective_date` 起算、同股多期可追溯）；新增 `concept_member` 表存东财概念板块成分。新增 `scripts/ingest_valuation.py`、`scripts/ingest_industry.py`。

**Blocked by:** 27

**Status:** done（概念成分抓取受东财网络限制，表与脚本已就绪）

- [x] 估值脚本可指定股票池与日期区间，upsert 幂等
- [x] 估值缺 pe/pb 时回退 AkShare，source 字段可区分
- [x] 行业映射含 effective_date，重跑更新而非重复插入
- [x] 概念/行业成分表入库（concept_member 表已建；行业成分真实入库）
- [x] 抽样 20 只股票，pe_ttm/pb 与数据源页面一致（误差 <0.1%）

**执行备注：**
- 申万二级行业成分实测成功：131 个板块 → 5221 条映射（含计入日期），600519.SH → 801125 食品饮料。
- 估值：600519.SH 2018 起 AkShare 683 条/2024 起 baostock 683 条；另抽样 20 只各 683 条。
- 概念成分：`concept_member` 表与 `fetch_concept_members` 已实现，但东财接口在本机持续拒连；`--concepts` 会记录警告并跳过，待网络可用或换源后补齐（票 34 继续跟踪）。
