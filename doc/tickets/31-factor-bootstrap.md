# 31: 因子注册 bootstrap + 生产因子计算

**What to build:** 新增 `scripts/bootstrap_factors.py`：扫描 `quant.factor.factors` 全部模块，收集 `_factor_spec` 并 `engine.register()`；输出注册/更新/跳过清单。流水线 `factors()` 对未注册因子写 warning 并计入结果，不再静默跳过。新增 `GET /api/factors/registry` 暴露注册表。

**Blocked by:** 30

**Status:** done

- [x] bootstrap 幂等，重复运行不升版本
- [x] 12+ 出厂因子全部 active，func_name 可导入
- [x] 流水线在真实数据上计算 ≥10 个因子并落盘
- [x] 未注册因子在返回体中可见（skipped_names）
- [x] 单测：注册→计算→落盘→读取闭环

**执行备注：** 装饰器只打标，注册必须显式执行；避免 import 副作用写库。

## 交付

- `quant/factor/bootstrap.py`：`discover_factor_specs()` 扫描包内模块收集 `_factor_spec`（校验 func_name 可导入、因子名不重复）；`plan_bootstrap()` 对比注册表产出新增/更新/跳过；`bootstrap_factors(conn)` 调 `LocalFactorEngine.register()` 显式落库。
- `scripts/bootstrap_factors.py`：`--dry-run` / `--json`；无变更时打印“注册表已是最新”。
- `quant/factor/registry.py`：同名注册时 params/preprocess/func_name 变化才升 version；仅 category/status 变化原地更新（retired → active 不升版本）。
- 流水线 `DefaultBackend.factors()`：生产因子集 = 策略引用 ∪ 注册表全部 active 因子；未注册/非 active 因子 `logger.warning` 并写入 `skipped_names`，不再静默跳过。
- PIT 财务面板修复：`_pit_financial_panel()` 取每票 `avail_date <= end` 的最新公告值（同公告日按 report_period 取最新），再前向填充到交易日；修复 `roe_ttm`/`profit_yoy` 在非公告日为空的问题。
- `GET /api/factors/registry`：返回 `{total, active, factors[]}`，支持 `category` 过滤。
- `tests/test_ticket31.py`：发现/分类/幂等（二次运行全 skipped、version 不变）/retired 复活不升版本/注册→计算→落盘→读取闭环/流水线告警与 skipped_names/注册表端点，共 7 项。

## 真实验收（2026-10-22）

- bootstrap 首跑 13 新增；再跑 13 跳过，version 全 1。
- 注册表 13 个全部 active，func_name 全部可导入。
- 补齐两融：`scripts/ingest_margin --range 2026-09-28 2026-10-22` 入库 29,547 条（约 2,110 只/日）。
- 库存策略：M3演示策略 + 出厂三配置（安装 `scripts.install_strategies`）。
- 真实流水线 factors 步：`{'factors': 10, 'skipped': 3, 'rows': 2147}`，10 个因子落盘
  （momentum_20 / ma_cross / rsi_14 / turnover_5d / volume_ratio_5 / pe_ttm / pb /
  roe_ttm / profit_yoy / margin_change_5d）；跳过 lhb_net / limit_up_status /
  main_net_flow_5d——龙虎榜、涨停池为东财源（本机被墙），资金流历史仅 1 个 THS 快照，
  不足 5 日窗口。
- 全量测试 428 passed。

## 2026-11-02 复核：「东财被墙」这句结论是错的

上面「真实验收」段写的 *跳过 lhb_net / limit_up_status / main_net_flow_5d——龙虎榜、涨停池为东财源（本机被墙）*，
两个断言都没经过验证就写进了票面。逐一实测后：

| 因子 | 原判定 | 实测结论 |
| --- | --- | --- |
| `lhb_net` | 东财被墙，不可算 | **错**。`ak.stock_lhb_detail_em(start_date, end_date)` 区间接口在本机可用，已按自然年回补 2015→2026：`top_traders` 166,841 行 / 2,872 个交易日 / 2015-01-05~2026-10-30。因子 2026-10-30 产出 73 只非空 |
| `limit_up_state`（原记作 limit_up_status） | 东财被墙，不可算 | **半错**。`stock_zt_pool_em` / `stock_zt_pool_zbgc_em` 可达，但只保留约 12 个交易日，历史无法回补 → 入库修复后正常产出（15 日 × 500 列，757 行） |
| `main_net_flow_5d` | 仅 1 个 THS 快照，不足 5 日 | **成立且更严重**。东财 `push2/push2his` 个股资金流历史确实不可达；可用备源同花顺只输出「采集当日的当前窗口排行」，没有带日期的历史，5 日面板无法回填 → 转 review 并 pin，见票 30 复核段 |

真正被墙的是 `push2.eastmoney.com` / `push2his.eastmoney.com` 两个主机，
不等于「所有东财接口都不可用」——把局部观测写成全域结论，代价是两个本可产出的因子被闲置了 11 天。

**当日重算结果**：注册表 active 因子 24 个，全部在 2026-10-30 落盘齐备
（`scripts.check_freshness` 的 factors 项为 ok，`daily` 项 ok）。
`limit_shakeout` 已 retired、`limit_down_reversal`/`main_net_flow_5d` 为 review，不计入 active 集。
