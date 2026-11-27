# 49: 合规红线风控矩阵 + Kill Switch + 审计日志

**What to build:** `quant/trading/compliance.py`：硬编码 P5 红线——9:20–9:25 / 14:57–15:00 不可撤单、撤单比例≥50%、涨停价挂大单再撤、挂单≥10 分钟成交<70%、3 分钟拉抬、关联账户对倒。`PreTradeRisk` 前置调用，违规单直接拒绝并记录。Kill Switch：手动/自动（断线、日回撤超限）暂停全部下单。全链路审计日志。

**Blocked by:** 48

**Status:** done

- [x] 构造全套红线违规单，预检 100% 命中
- [x] Kill Switch 触发后所有网关拒单
- [x] 审计日志含请求、风控结果、网关响应
- [x] 时间窗口按交易所时区判定
- [x] 单测：边界时刻 9:20:00 / 9:25:00

**执行备注：** 红线规则变更必须走代码评审，不做运行时配置。

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/trading/compliance.py` | 六类红线预检、合规审计、Kill Switch、`GuardedGateway`、`ComplianceGate` |
| `quant/trading/risk.py` | `PreTradeRisk` 可选注入 `compliance`，`compliance_context` 提供时前置评估 |
| `quant/trading/live.py` | `ValidationChannel` 支持 `kill_switch`，熔断时记录 `killed` 并拒单 |
| `scripts/live_drill.py` | 演练通道接入 Kill Switch，熔断退出码 3 |
| `tests/test_ticket49.py` | 56 条测试 |

## 六类硬编码红线

阈值与代码常量同文件，全部硬编码；**不提供运行时配置开关**，变更必须改代码评审。

| 代码 | 触发条件 | 适用动作 |
| --- | --- | --- |
| `NO_CANCEL_WINDOW` | Asia/Shanghai `[09:20, 09:25)` 或 `[14:57, 15:00)` | 撤单 |
| `CANCEL_RATIO_50` | 撤单笔数 / 申报笔数 ≥ 50%（`submitted>0`） | 撤单/申报 |
| `LIMIT_UP_LARGE_CANCEL` | 买入、价格 ≥ 涨停价，且金额 ≥ 100 万或数量 ≥ 30 万股后撤单 | 撤单 |
| `UNFILLED_10MIN_CANCEL` | 挂单 ≥ 10 分钟且成交率 < 70% 撤单 | 撤单 |
| `PULL_PRESS_3MIN` | 3 分钟涨跌 ≥ 4%（上证 50 为 2%）时的大额顺势单，或 10:00 前的反向单（金额 ≥ 100 万或数量 ≥ 10 万股） | 申报 |
| `WASH_TRADE_10PCT` | 关联账户成交占全天 ≥ 10% 或收盘集合竞价 ≥ 30% | 申报 |

`ComplianceChecker.check` 不短路，一次返回全部命中项；`checked` 列明本次实际
可比对的规则。时间窗口左闭右开：`09:20:00` 拒绝、`09:25:00` 允许、
`14:57:00` 拒绝、`15:00:00` 允许。无时区时间按交易所时区解释，UTC 时间先换算。

## Kill Switch

`KillSwitch` 状态为 `active/reason/source/operator/triggered_at/detail`：

- **手动**：`trip(reason, operator=...)`；
- **自动**：`on_disconnect()`、`observe_gateway(PAUSED)`、
  `on_daily_return(return)`（回撤 ≥ `max_daily_drawdown`，默认 2%）；
- **拒绝**：`ensure_clear()` 在触发时写 `kill_switch_reject` 审计并抛 `TradingHalted`；
- **重置**：`reset(operator, reason)` 必须给出非空操作者，写 `kill_switch_reset`
  并保留上一状态快照。

`GuardedGateway` 包装任意网关：`submit/cancel` 先过 `ensure_clear`，触发后抛
`TradingHalted` 且**不触达底层网关**；`connect/query/heartbeat/close/status`
透传，只读查询在熔断后仍可用。心跳后自动检查 `PAUSED` 状态。

`ValidationChannel` 接受 `kill_switch`：熔断时在人工确认与网关调用之前拒绝，
落一条 `decision="killed"`、`gateway_touched=false` 的复核记录。

## 审计

`AuditEvent(event_id, occurred_at, event_type, order_id, payload)`，`JsonlAuditLog`
逐行追加并 `fsync`。`ComplianceGate` 负责三类事件：

| 事件 | 内容 |
| --- | --- |
| `order_request` | 动作、操作者、标的、方向、数量、价格 |
| `compliance_result` | `approved`、命中代码、明细、已检查规则 |
| `gateway_response` | 网关响应或错误 |

Kill Switch 事件：`kill_switch_trip` / `kill_switch_reset` / `kill_switch_reject`。
`ComplianceGate.require` 在拒绝时抛 `ComplianceRejected`（携带完整
`ComplianceDecision`），审计先行写入。

## PreTradeRisk 前置

```python
risk = PreTradeRisk(compliance=ComplianceChecker())
decision = risk.evaluate(
    order,
    price,
    risk_context,
    compliance_context=ComplianceContext(as_of=..., limit_up_price=...),
    action="submit",  # 或 "cancel"
)
```

命中任一红线立即返回 `approved=False`，`checked=("compliance",)`，不再计算标准
五条；未命中时 `checked` 以 `"compliance"` 开头并继续原五条。未提供
`compliance_context` 时行为与票 43 完全一致。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket49.py -q
56 passed
.venv/bin/python -m pytest -q
779 passed
```

覆盖：时间窗口全部边界（09:19:59/09:20:00/09:24:59/09:25:00/14:56:59/
14:57:00/14:59:59/15:00:00）、UTC 与无时区换算、六类红线逐项命中与阈值边界、
六类代码全命中矩阵、撤单比例 50% 边界、涨停大单判定、未成交撤单、3 分钟
拉抬（主板/上证 50/顺势/反向/10:00 前后/小单/样本不足）、对倒占比、Kill Switch
手动与自动触发、重置校验、`GuardedGateway` 拒单且不触达底层、审计三类事件、
JSONL 往返、`PreTradeRisk` 前置短路、验证通道熔断记录。

## 演练结果

构造订单 `600000.SH 买 300,000 股 @ 11.00`，在 `09:21` 撤单：
预检同时命中 `NO_CANCEL_WINDOW` 与 `LIMIT_UP_LARGE_CANCEL`；审计写入
`order_request → compliance_result → gateway_response` 三行 JSONL。
Kill Switch 手动触发后 `GuardedGateway.submit` 抛 `TradingHalted`，底层网关
未被调用（桩对象内的 `AssertionError` 未触发）。

## 限制

- 关联账户对倒、3 分钟拉抬依赖调用方提供成交/价格与账户关联数据；当前仓内
  没有账户关联图谱与逐笔全市场成交源，规则本身可用但实际判定需上游喂数。
- 撤单比例为调用方给定窗口内的累计值，窗口口径由上游决定；未绑定交易所
  实时申报流水。
- Kill Switch 状态仅存内存，进程重启即失效；未持久化到 PG 或独立风控服务。
- 审计为本地 JSONL，未接入 PG 审计表、集中日志或告警通道。
- `ValidationChannel` 只检查 Kill Switch，尚未把 `ComplianceGate` 全量红线
  接入验证通道；验证通道的单笔金额上限本身已限制风险敞口。
- 红线阈值是 2024 年交易所规则的固化快照，规则变更需人工改代码并回归。
