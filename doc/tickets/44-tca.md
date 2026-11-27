# 44: TCA 记录与周报

**What to build:** `tca_record` 表：订单号、标的、方向、计划价、成交均价、滑点、延迟、成交量占比、市场状态。每日/每周聚合报告（滑点均值/波动、延迟分位、成交率），API + CLI。明确区分"程序行为校准"与"真实成交质量"。

**Blocked by:** 43

**Status:** done

- [x] 每笔成交写 TCA 记录，缺失字段为 NULL 不补零
- [x] 周报生成滑点/延迟/成交率摘要
- [x] 仿真与实盘 source 字段隔离
- [x] 报告含样本量与置信提示
- [x] 单测：滑点计算符号与基准价选择

**执行备注：** 仿真 TCA 结论不得表述为真实市场成交质量。

---

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/tca.py` | `TcaRecord` / `compute_slippage` / `select_benchmark_price` / `build_record` / `TcaRecorder` / 内存与 PG 存储 / 日周聚合 / 文本表 |
| `scripts/run_tca.py` | CLI：按日期、来源、周期生成 JSON 报告 |
| `quant/api/repository.py` | `PgRepository.tca_summary` + `Repository` 协议方法 |
| `quant/api/app.py` / `schemas.py` | `GET /api/tca/summary` + `TcaSummaryResponse` |
| `scripts/bootstrap_db.sql` | `tca_record` 表、唯一索引与日期/来源索引 |
| `tests/test_ticket44.py` | 13 条测试 |
| `data/reports/ticket44/` | 真实库 + 600000.SH 冒烟报告 |

### 滑点与基准价

- 滑点统一为**正数 = 不利成本**：
  - 买入：`(成交均价 - 基准价) / 基准价`
  - 卖出：`(基准价 - 成交均价) / 基准价`
  - 价格改善为负数；报告以 bps（×1e4）展示。
- 基准价类型：`prev_close` / `open` / `signal_close` / `arrival`；由
  `select_benchmark_price` 显式选择，缺失或非正数直接报错，不回退其他价格。
- 有成交数量但无成交均价、成交量占比越界、成交数量超过订单数量等均拒绝写入。

### 记录与存储

`tca_record` 关键字段：`order_id`、`trade_date`、`strategy_id`、`symbol`、`side`、
`source`、`benchmark_kind`、`planned_price`、`avg_fill_price`、`order_quantity`、
`filled_quantity`、`slippage`、`latency_ms`、`participation_rate`、`market_state`。

- 缺失的成交价/延迟/占比/市场状态保持 `NULL`，不写 0。
- 唯一索引 `(order_id, source)`；同一订单可分别保留仿真与实盘记录，重复写入按
  upsert 更新。
- `TcaRecorder(store, source=...).record_order(oms_order, ...)` 从 OMS 订单生成
  记录，可由执行层在成交后调用。

### 聚合口径

| 指标 | 口径 |
| --- | --- |
| 成交率 | `sum(filled_quantity) / sum(order_quantity)`（按数量加权） |
| 滑点均值 | 非 NULL 滑点算术平均，bps |
| 滑点波动 | 非 NULL 滑点样本标准差（n≥2，否则 NULL） |
| 延迟分位 | 非 NULL 延迟的 p50/p90/p99，线性插值 |
| 成交量占比 | 非 NULL 占比算术平均 |
| 样本量 | 滑点/延迟/占比各自的有效样本数 |

日聚合键为交易日；周聚合键为 ISO 周（如 `2026-W44`）。

### 来源隔离

| source | scope | 可表述为真实成交质量 |
| --- | --- | --- |
| `paper` | 程序行为校准 | 否 |
| `replay` | 历史重放校准 | 否 |
| `live` | 真实成交质量 | 是 |

混合来源报告标记为“混合来源”，`is_real_execution_quality=false`，并明确提示
禁止将仿真结论表述为真实成交质量。置信等级按滑点样本量划分：<10 低、10–29 中、
≥30 相对稳定。

## API 与 CLI

```bash
.venv/bin/python -m scripts.run_tca \
  --start 2026-10-26 --end 2026-10-30 --period weekly --source paper
```

```text
GET /api/tca/summary?start=2026-10-26&end=2026-10-30&period=weekly&source=paper
```

未知来源、未知周期、起始日晚于结束日返回 422。CLI 输出 JSON 并打印总览与分周期
表格；非 live 来源额外打印警告。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket44.py -q
13 passed
.venv/bin/python -m pytest -q
632 passed
```

覆盖：买卖滑点符号与价格改善、四种基准价选择与缺失报错、NULL 字段不补零、
成交量占比与非法参数、存储 upsert/过滤、日/ISO 周分桶、均值/样本标准差/分位/
加权成交率、NULL 样本排除、source 隔离与措辞、置信等级、OMS 订单记录、API
成功与 422。

## 真实数据冒烟

600000.SH 最近 5 个交易日，paper 来源，开盘价为基准，成交价模拟 5bp 不利：

```
TCA daily | 来源 paper | 程序行为校准 | 真实成交质量=False
全部   5 单 | 成交率 95.00% | 滑点均值 +5.00bps | 波动 0.00 | 延迟 p50 130ms / p90 170ms
2026-W44 5 单 | 成交率 95.00% | 滑点均值 +5.00bps | 延迟 p50 130ms / p90 170ms
置信：low — 滑点样本量 5 < 10，结论不稳定，仅供参考。
```

API 真实库冒烟：`200`，`source=paper`、`scope=程序行为校准`、
`is_real_execution_quality=false`、5 条记录、1 个周桶；非法来源返回 422。
JSON 见 `data/reports/ticket44/tca_daily_smoke.json`、
`tca_weekly_smoke.json`、`tca_weekly_2026-10-26_2026-10-30_paper.json`。

## 限制

- 尚无真实券商成交（`source=live`）数据；当前冒烟只能证明程序行为校准链路，
  不能作为真实成交质量结论。
- TCA 记录由执行层显式调用 `TcaRecorder` 写入；尚未在 OMS 状态迁移中自动挂钩，
  因为计划价/基准价/延迟需要执行层上下文。
