# 47: L2 订单簿回放 + 打板可行性报告

**What to build:** `quant/replay/l2.py`：本地 tick/逐笔文件 → 订单簿重建（买卖档位、逐笔成交），回放接口；打板可行性报告：排队位置、成交概率、封板前可买量。数据不足时报告结论明确为"未验证"。

**Blocked by:** 46

**Status:** done

- [x] 订单簿重建对构造样本逐档校验
- [x] 回放可指定时间范围与速度
- [x] 打板报告输出成交概率与样本量
- [x] 无 L2 数据时返回"未验证"而非猜测
- [x] 单测：撮合队列位置计算

**执行备注：** 真实 L2 数据源需另购，本票只定义格式与回放。

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/replay/l2.py` | 本地文件加载、订单簿重建、事件流回放、打板观测与报告 |
| `quant/replay/__init__.py` | 原 `quant/replay.py` 平移为包入口（`ReplayService` 导入路径不变） |
| `scripts/limit_up_report.py` | 单日打板报告 CLI，无 L2 数据时输出“未验证” |
| `tests/test_ticket47.py` | 27 条测试 |

## 本地 L2 文件格式

真实 L2（十档快照/逐笔成交）需另行采购；本票只固定落盘格式与回放语义。

快照 `*.parquet` 或 `*.csv`：

```text
datetime, symbol, bid_price_1, bid_volume_1, ask_price_1, ask_volume_1,
bid_price_2, bid_volume_2, ask_price_2, ask_volume_2, ...
```

逐笔成交：

```text
datetime, symbol, price, volume[, side]
```

- 价格单位元，成交量单位股；时间按 `Asia/Shanghai` 解释，带时区会转换为
  本地无时区时间。
- 缺档位用 NaN；量为 0 或价格非正的档位在重建时跳过。
- 文件可跨标的，加载时必须用 `symbol` 过滤；跨日文件必须用 `trade_date` 过滤。
- `.txt`/`.json` 等未定义格式直接报 `L2DataError`，不做猜测解析。

## 订单簿重建

`OrderBook.from_snapshot(row, depth=None)`：

- 自动发现 `bid_price_N`/`ask_price_N` 的最大档位，`depth` 可截断；
- 买盘按价格降序、卖盘升序；同侧重复价位、负量、买一 ≥ 卖一（交叉簿）均报错；
- `is_sealed(limit_price)`：买一等于涨停价、涨停价上有买单、卖盘没有 ≤ 涨停价的卖单；
- `bid_volume_at(price)` 汇总该价位买量，即封板时“排在前面的量”。

`L2Replay(day).books()/trades()/events(start, end)` 将快照与逐笔合并为事件流：
按时间排序，同一时间戳快照先于逐笔。`replay(start, end, speed, emit, sleeper)`
返回 `ReplayStats`，按 `(事件时间差 / speed)` 调用 `sleeper`；`speed<=0` 报错。

## 打板可行性报告

`observe_limit_up(day, limit_price)` 提取：

| 字段 | 定义 |
| --- | --- |
| `seal_time` | 首个满足封板条件的快照时间 |
| `queue_position` | 封板快照涨停价上的买量（排队在前的股数） |
| `buyable_volume_before_seal` | 封板前成交价 ≤ 涨停价的逐笔量之和 |
| `post_seal_volume` | 封板后成交价 = 涨停价的逐笔量之和 |

`analyze_limit_up(day, limit_price, history, min_samples=5, queue_bounds=(0.5, 2.0))`：

- 历史样本只保留已封板、有排队量与封板后成交量、且排队量落在
  `[0.5×, 2.0×]` 当前排队量的观测；
- 成交概率 = `post_seal_volume >= queue_position` 的样本占比，
  语义是“排在队尾的买单当日是否被消化”；
- 只有 `sample_n >= min_samples` 才输出概率并标记 `verified=true`；
- 无快照 → `未验证：无 L2 快照数据`；有快照无逐笔 → `未验证：缺少逐笔成交数据`；
- 未封板 → `未封板`（`verified=false`，不输出概率）；
- 样本不足 → `未验证：封板样本不足（n=x < 5）`；
- 合成样本会在 `notes` 中显式标注，不冒充真实数据。

`infer_limit_price(pre_close, ratio)` 四舍五入到分；`limit_ratio_for(symbol, is_st)`
按板块返回 10%/20%/30%，ST 主板 5%。

## CLI

```bash
# 真实日线确认涨停价（000596.SZ 2026-10-30：前收 87.00 → 涨停 95.70，收盘 95.70）
.venv/bin/python -m scripts.limit_up_report \
  --symbol 000596.SZ --date 2026-10-30 --limit-price 95.70 \
  --out data/reports/ticket47/real_000596_SZ_2026-10-30.json

# 有本地 L2 文件时
.venv/bin/python -m scripts.limit_up_report \
  --symbol 000596.SZ --date 2026-10-30 \
  --snapshots /path/snapshots.parquet --trades /path/trades.parquet \
  --pre-close 87.00 --history-json history.json --synthetic
```

未提供 `--snapshots` 时构造空 L2 日，直接输出“未验证”，不会生成虚假排队量。
报告默认打印 JSON，`--out` 落盘。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket47.py -q
27 passed
.venv/bin/python -m pytest -q
700 passed
```

覆盖：档位排序/最优价、交叉簿与重复价位拒绝、NaN/零量档位跳过、depth 截断、
封板判定与价位买量、parquet/csv 加载与时区/大小写规范化、缺失字段、跨标的/
跨日过滤、事件排序与同刻快照优先、时间范围、倍速 sleep、封板时排队量与
封板前后成交量、未封板、无快照/无逐笔/样本不足的“未验证”、概率与样本量、
排队量过滤、涨跌停比例与涨停价、观测序列化。

## 冒烟

真实数据（无 L2）：000596.SZ 2026-10-30 为真实涨停（前收 87.00，收盘 95.70，
+10%），CLI 输出：

```
data_available=false, verified=false
conclusion=未验证：无 L2 快照数据，无法重建封板时排队量
```

构造样本（显式 `--synthetic`）：09:45 封板，排队 120,000 股，封板前成交 25,000 股，
封板后成交 90,000 股；历史 6 条同量级样本中 3 条封板后成交量 ≥ 排队量：

```
封板 09:45:00 | 排队 120000 | 封板前可买 25000 | 封板后成交 90000
成交概率 50.00%（n=6）| verified=true | notes 标注合成数据
```

回放：09:45–10:00 范围、60 倍速 → 4 个快照 + 2 笔逐笔，模拟 900 秒，
`wall_seconds=15`。报告见
`data/reports/ticket47/real_000596_SZ_2026-10-30.json` 与
`data/reports/ticket47/synthetic_000596_SZ_2026-10-30.json`。

## 限制

- 无真实 L2 数据源；合成样本只证明重建、回放与报告链路，概率没有市场意义。
- 排队位置只统计快照可见买量，不含隐藏单、撤单与交易所撮合细节；
  “成交概率”是样本频率，不是严格撮合模拟。
- 封板判定依赖快照粒度；快照间隔内的一秒封板/炸板无法还原。
- 历史样本需由调用方按各自交易日的涨停价逐日 `observe_limit_up` 生成；
  CLI 只接受已生成的 `history.json`。
