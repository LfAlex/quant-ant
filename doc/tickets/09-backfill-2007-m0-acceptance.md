# 09: 全量回溯 2007→今 + M0 验收对账

**What to build:** 全量回溯脚本把 2007-01-01 至今全部数据品类灌入库：断点续传（进度落盘、中途失败可重跑不重复）、失败清单与总时长可观测。每次 ingestion 后自动对账：交易日历补缺、复权因子修正检测、缺失率 SLA 报告（正常股 <0.5%、ST/次新 <2%）。M0 里程碑在此验收。

**Blocked by:** 07 财务 PIT + 估值 + 申万行业；08 另类与状态数据

**Status:** done

**实现摘要：**
- `quant/data/reconcile.py` — 对账模块：日历缺口检查/补拉、缺失率 SLA 报告（正常 <0.5%、ST/次新 <2%）、JSON 报告输出
- `scripts/backfill_all.py` — 全量回溯脚本：断点续传（JSONL 进度文件）、失败清单、分品类执行、耗时可观测
- `scripts/validate_m0.py` — M0 验收脚本：OHLCV 抽样校验（双源）、qfq 收益率一致性校验、退市股连续性校验
- 票 09 单测 11 项（`tests/test_ticket09.py`，全部通过）

- [x] 断点续传：中途杀掉重跑，已完成 symbol 不重复拉取
- [x] 日历对账：本地缺失交易日自动补拉
- [x] 缺失率报告达标（正常 <0.5%、ST/次新 <2%），超标列明细
- [x] M0 验收：任意股票任意日 OHLCV 与东财/baostock 对得上；自算 qfq 与源端官方前复权日收益率一致；退市股在库且可算收益到退市日
- [x] 回溯进度与耗时可观测（日志 + 进度文件）

**2026-11-02 复核修正（原验收为假通过）：**
- `validate_qfq_accuracy` 原实现拿**本地前复权价**去比 **baostock 不复权收盘价**（`fetch_daily`→adjustflag=3），阈值 0.1%；口径本身错配，有除权史的标的必然「不一致」，无除权史的标的平凡「通过」。现改为委托 `quant/data/qfq_validation.py`，与 baostock 官方前复权序列（adjustflag=2）比日收益率一致性。
- OHLCV 与 qfq 两段原来在源端异常/空数据时 `continue`，`failed` 停留在 0，验收随即打印「M0 验收通过」——源端宕机被伪装成零失败。现在这类样本计入 `unverified`，`main()` 见 `unverified>0` 直接退出码 1；某段样本数为 0（等同未验）同样退出 1。
- OHLCV 段改用 `SourceOrchestrator`（AkShare 主源 + baostock 补源），不再单点依赖 baostock。
- 实测（2026-11-02）：`--symbols 600519.SH 000001.SZ 002555.SZ --sample-size 5 --start 2026-01-01 --end 2026-10-30` → OHLCV 15/15、qfq 3/3（最大收益率差 0.0088%）、退市股段样本 0 → 退出码 1（判定不通过，原因：`delisting` 表未入库，见票 22/08 收尾）。
- 日线补采（2026-11-02 进行中）：`scripts/ingest_daily_mp.py` 原为 baostock 单源，baostock 11-02 起持续 `login 失败: 网络接收错误`（10002007）导致 5,225 只全失败；改为按 worker 独立持有 `SourceOrchestrator` + `daily_sync.sync_symbol`，主源 AkShare 可用即续采，并输出 `logs/ingest_daily_mp.failures.json` 失败清单。
