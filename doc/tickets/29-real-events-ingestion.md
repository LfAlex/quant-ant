# 29: 除权除息事件真实抓取

**What to build:** 用 AkShare `stock_fhps_detail_em` 抓分红送转（含除权除息日、股权登记日、派息/送股/转增），baostock `query_dividend_data` 作补源；替换 `scripts/ingest_events.py` 的 mock。复用 `detect_event_changes` 记录修正，`store_events` 幂等入库；支持 `--symbols/--all/--since`。

**Blocked by:** 27

**Status:** done

- [x] 两个数据源字段映射与单位（每股派息/每 10 股）统一
- [x] mock 路径删除，脚本默认只走真实源
- [x] 重复运行不产生重复事件，事件变更写日志
- [x] 600519.SH 历史分红条数与公开数据一致（抽样 ≥5 年）
- [x] 复权引擎用真实事件重算后 qfq 首日价格合理

**执行备注：** 除权日缺失事件跳过并记录，不得编造日期。
- 单位统一：akshare 东财按每 10 股披露（除以 10 得每股），baostock `query_dividend_data` 直接给每股。
- ~~AkShare 东财分红送转为主源，baostock `query_dividend_data` 备源~~ **口径已由票 58 作废**：主源非空即返回会让 baostock 永不出场，双源分歧被 upsert 顺序吃掉。现在两源都抓、按 (symbol, ex_date, event_type) 求并集，逐源观测进 `corporate_event_source` 台账，生效值按 `ruling > akshare > baostock` 优先级由 `refresh_effective` 重算。
- 真实入库：600519.SH 25 条（2007-07-13 ~ 2026-06-26，akshare）、000001.SZ 22 条（2012-10-19 ~ 2026-09-24，baostock）。
- 复权引擎缺陷同步修正（详见票 05 执行备注）：qfq 以最新日为锚，600519 首日 qfq 45.89 / 末日 1318.49（=raw），连续性校验通过。
- 测试 `tests/test_ticket29.py` 4 项通过。
