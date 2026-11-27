# 27: 财务 PIT 真实抓取（baostock 主 + AkShare 备）

**What to build:** 实现两个 adapter 的 `fetch_financials()`：baostock `query_profit_data` / `query_balance_data` / `query_growth_data` 逐季拉取，取 `pubDate` 作公告日、`statDate` 作报告期，`avail_date` = 公告日 + 1 交易日；AkShare `stock_financial_analysis_indicator` 作备源，公告日缺失时标注 `source=akshare_est` 并按法定披露截止日回退。新增 `scripts/ingest_financials.py`，支持 `--symbols`、`--all`、`--since`、断点续传。

**Blocked by:** 07（财务 PIT 表与视图）、26

**Status:** done

- [x] baostock 财务三表按年度/季度抓取并标准化为 `FinancialReport`
- [x] 公告日缺失有明确回退规则且 source 字段可区分
- [x] 增量脚本可断点续传，重复运行不产生重复行
- [x] 构造"公告前一日不可见"样本，PIT 查询仍严格
- [x] 全市场抽样 ≥20 只股票入库且 roe/profit_yoy 非空

**执行备注：**
- `fetch_financials` 已接入两适配器：baostock 三表合并（pubDate 精确），AkShare `stock_financial_abstract_ths`（法定截止日保守回退，source=akshare_est）。
- `scripts/ingest_financials.py` 支持 auto/baostock/akshare 选源、断点续传、dry-run；精确源入库前清除同期估计行。
- 实测 600519.SH 2022–2026 入库 18 条，PIT 在公告日当天不可见、次日可见。
- 测试 7 条通过；ruff clean。
