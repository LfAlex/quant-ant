# 46: 日内策略基类 + 盘中确认执行器

**What to build:** `quant/intraday/strategy.py`：1min/5min 基类与竞价/突破/回踩/止损止盈样例。`quant/intraday/confirm.py`：读取 `next_day_confirm` 条件表，按盘中快照判定确认/放弃并落 `confirm_event`；支持 replay 模式（历史分钟线）与 live 模式（实时源接口，缺失时禁用）。日终与实时指标严格隔离。

**Blocked by:** 45

**Status:** done

- [x] replay 模式可零人工跑通一个交易日
- [x] 条件表每条规则有明确判定函数
- [x] 实时源未配置时明确禁用而非伪造
- [x] 确认/放弃事件可审计（输入快照+规则+结果）
- [x] 单测：9:50 跌破均价 → 放弃

**执行备注：** 执行器只做观察与判定，不直接下单；下单走 P3 网关。

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/intraday/strategy.py` | 快照/信号类型、1min/5min 基类、VWAP/量比/开盘区间上下文、四个样例策略 |
| `quant/intraday/confirm.py` | 条件规则函数、确认状态机、replay/live 执行器、内存/PG 审计存储 |
| `quant/intraday/__init__.py` | 对外导出 |
| `scripts/replay_confirm.py` | 单日回放 CLI（优先分钟线，可选用真实日线合成路径） |
| `scripts/bootstrap_db.sql` | `confirm_event` 表与索引 |
| `tests/test_ticket46.py` | 23 条测试 |

## 策略样例

| 策略 | 频率 | 判定 |
| --- | --- | --- |
| `AuctionConfirmStrategy` | 1min | 首根分钟线跳空在区间且量比投影达标 → 确认 |
| `OpeningRangeBreakoutStrategy` | 5min | 开盘区间只观察；突破上沿确认，跌破下沿放弃 |
| `VwapPullbackStrategy` | 1min | 收盘跌破 VWAP 放弃；回踩后重新站上 VWAP 确认 |
| `StopLossTakeProfitStrategy` | 1min | 触及止损/止盈 → 只产生 exit 信号 |

5min 基类由 1min 按 `resample("5min", closed="right", label="right")` 聚合，
open/high/low/close/volume/amount 分别 first/max/min/last/sum/sum。

## 确认规则

条件表沿用票 36 的 `conditions`：

| 规则 | 函数 | 判定时点 |
| --- | --- | --- |
| 开盘跳空 | `check_open_gap` | 首根快照，越界立即放弃 |
| 量比 | `check_money_rate` | 决策截止（默认 10:00） |
| 不破前收 | `check_intraday_hold` | 决策截止；`intraday_confirm=false` 时跳过 |
| 均价确认 | `check_vwap` | 任意快照跌破即放弃；可配置关闭/容忍度 |

量比投影 = 累计成交额 × 240 /（T 日成交额 × 已交易分钟数），午休不计。
每个事件保存 `snapshot`（价、VWAP、跳空、累计量额、量比、已交易分钟）、
`checks`（每规则 observed/threshold/passed）与 `decision/rule/reason`。

## 审计表

```sql
CREATE TABLE IF NOT EXISTS confirm_event (
  event_id     bigserial PRIMARY KEY,
  signal_date  date NOT NULL,
  trade_date   date NOT NULL,
  strategy_id  integer NOT NULL REFERENCES strategy_config(strategy_id),
  symbol       varchar(16) NOT NULL,
  mode         varchar(8) NOT NULL CHECK (mode IN ('replay', 'live')),
  decision     varchar(16) NOT NULL CHECK (decision IN ('confirmed', 'abandoned')),
  rule         varchar(32) NOT NULL,
  observed_at  timestamptz NOT NULL,
  snapshot     jsonb NOT NULL DEFAULT '{}'::jsonb,
  checks       jsonb NOT NULL DEFAULT '{}'::jsonb,
  reason       text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trade_date, strategy_id, symbol, mode)
);
```

同一标的同一模式重跑幂等覆盖；`mode` 隔离 replay/live。已应用到真实 PostgreSQL。

## 隔离与 live 边界

- `PgConfirmStore.load_candidates` 不读取 `realized`，盘中判定只用观察时点之前的
  分钟快照与 T 日收盘参考值。
- `ConfirmRun.to_dict()` 固定输出 `metric_scope=intraday`、`daily_metrics_used=false`；
  事件快照不含 `realized`/`next_close`。
- live 必须显式注入 `RealtimeSource`；`source=None` 或 `available()=false` 抛
  `LiveSourceUnavailable`，不写任何事件。`build_realtime_source` 在未配置
  `QUANT_INTRADAY_REALTIME_URL` 或缺少适配器时返回禁用源。
- 执行器只产 `confirm_event`，不调用网关、不产生订单。

## 回放 CLI

```bash
.venv/bin/python -m scripts.replay_confirm \
  --signal-date 2026-10-29 --trade-date 2026-10-30 --strategy-id 21
```

- 分钟线优先经 `MinuteStore` 读取 `data/minute/date=...`；
- `--synthetic-from-daily`：无分钟线时用 T+1 真实日线 OHLC/成交量生成确定性路径，
  仅用于打通链路，事件 `snapshot.synthetic_symbols` 会标注；
- `--dry-run` 不写 `confirm_event`；报告默认写
  `data/reports/ticket46/confirm_replay_<T>_<T+1>.json`。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket46.py -q
23 passed
.venv/bin/python -m pytest -q
673 passed
```

覆盖：交易分钟（午休）、1min→5min 聚合、四样例策略、四规则函数、9:50 跌破均价
放弃、条件全满足确认、跳空越界、破前收、量比不足、缺数据/不完整时段/缺参考值、
跨日期快照隔离、事件审计字段、replay 幂等、realized 不进入事件、live 缺源禁用、
注入源 live 成功、参数校验。

## 真实数据冒烟

使用 2026-10-29 真实 `next_day_confirm`（策略 21，5 个候选）与 2026-10-30 真实
日线 OHLC/成交量合成分钟路径，回放并写入真实 `confirm_event`：

```
replay 2026-10-29 -> 2026-10-30 | 候选 5 | 确认 3 | 放弃 2 | 写入 5 | 模式 replay
000333.SZ confirmed conditions_met 10:00
600900.SH confirmed conditions_met 10:00
601728.SH abandoned open_gap       09:31  跳空 +0.7153% 不在 [-1.1679%, +0.1453%]
601857.SH confirmed conditions_met 10:00
601919.SH abandoned open_gap       09:31  跳空 +1.3797% 不在条件区间
```

库内抽查 5 条 `confirm_event`：规则、observed_at、snapshot（price/vwap/open_gap/
projected_money_rate）、checks 四规则齐全，`synthetic_symbols` 标注为合成路径。
报告见 `data/reports/ticket46/confirm_replay_2026-10-29_2026-10-30.json`。

## 限制

- 当前无真实分钟行情；冒烟路径由日线合成，只能证明链路与审计，不能用于评价策略。
- 前收/前日成交额取自未复权日线；若 T 与 T+1 之间有除权，跳空与量比会失真，
  接入真实分钟源后应改用复权基准。
- `intraday_hold` 在决策截止时点判定（不要求全天不破前收），更贴近盘中确认语义。
- live 仅有接口与禁用策略，尚无行情适配器；真实接入需实现 `RealtimeSource`。
- 均价规则默认开启（`require_vwap_hold=true`），与票 36 条件表独立，可通过
  `ConfirmParams` 调整或关闭。

## 2026-11-02 复核：replay 跑通用的是合成分钟线

`confirm_event` 现有 5 条（2026-10-30，mode=replay），全部来自日线合成的分钟路径：
`data/minute/` 为空目录（0 分区），`scripts/replay_confirm.py` 的
「优先读分钟线、否则回落合成」逻辑只能走后者。

因此「replay 模式可零人工跑通一个交易日」需要限定：**链路与判定函数为真，
盘中快照的价格路径为合成**。真实分钟线入库见新增任务
`scripts/ingest_minutes.py`（写入侧走 `quant/data/minute_store.py`），
入库后回放报告需区分 `source: minute | synthetic`，不能把合成结果当作盘中确认绩效。

### 2026-11-02 复核补记：真实分钟线回放已跑通，并暴露默认参数的失败模式

抓取侧（票 45）落地后重放「2026-10-29 条件 → 2026-10-30 分钟线」，
回放报告 `minute_source="parquet"`、`synthetic_symbols=[]`——
这次判定读的是真实 bar，不再是日线合成路径：

| 参数 | 确认 | 放弃 | 首个判定时点 |
| --- | --- | --- | --- |
| `min_bars=1, vwap_tolerance=0`（代码默认） | 0 | 5 | 09:31–09:32 全部 `vwap_break` |
| `min_bars=5, vwap_tolerance=0.002` | 2 | 3 | 09:35 之后，2 只在 10:00 `conditions_met` |

结论要分两层写清楚：

1. **链路为真**：状态机、VWAP/量比/跳空/前收四项 checks、`confirm_event` 落库
   （5 行覆盖原合成行，`snapshot` 里 `source=replay`，observed_at 带 Asia/Shanghai）
   都在真实盘中序列上走通。
2. **默认参数不可用**：`min_bars=1` 且容忍度为 0 时，第一根 bar 的
   `amount/volume` 与收盘价的微小差异就足以判死整只候选，5/5 在 09:31 放弃，
   「确认」分支在生产默认配置下永远不会触发。同一模块里的
   `VwapPullbackStrategy` 默认 `min_bars=5`（`quant/intraday/strategy.py:400`），
   两处口径不一致。已加对照测试
   `test_min_bars_default_kills_candidate_on_first_bar_noise` 与
   `test_min_bars_gates_first_bar_noise` 把这个差异钉住。

未解决（不改默认值，留给配置侧）：`ConfirmParams` 仍是硬编码默认，没有从
`strategy_config` 的确认规则取值；回放 CLI 只加了 `--min-bars/--vwap-tolerance`
供逐次调参，并在报告 `params` 字段记录所用参数。把这两个旋钮接进票 36 的
配置模型才算闭环。
