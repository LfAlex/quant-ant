# 43: OMS 状态机 + PreTradeRisk

**What to build:** `quant/trading/oms.py`：订单状态机 PendingNew→New→PartiallyFilled→Filled / Rejected / Canceled，超时 30 秒告警，状态迁移落库。`quant/trading/risk.py`：单笔≤日均量 1%、单票≤5% 资产、行业偏离≤10%、撤单率≤20%、日回撤≤2% 硬校验，拒绝原因结构化。

**Blocked by:** 42

**Status:** done

- [x] 非法状态迁移被拒绝并记录
- [x] 30 秒超时订单自动告警
- [x] 五条风控规则各有命中测试样例
- [x] 风控拒绝不改变订单状态（原单保持 Rejected 前状态）
- [x] 单测覆盖边界值与累计撤单率

**执行备注：** 风控参数来自配置，不硬编码魔数。

---

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/trading/oms.py` | `OmsState` / `ALLOWED_TRANSITIONS` / `OmsOrder` / `OmsTransition` / `OrderManager` / 超时告警 / `InMemoryOmsStore` / `PgOmsStore` |
| `quant/trading/risk.py` | `RiskLimits` / `RiskContext` / `RiskViolation` / `RiskDecision` / `PreTradeRisk` |
| `quant/strategy/config.py` | 新增 `risk: RiskConfig` 配置段（五项阈值，默认值同票面） |
| `scripts/bootstrap_db.sql` | 新增 `trading_order`、`trading_order_transition` 两表及索引 |
| `tests/test_ticket43.py` | 25 条测试 |
| `data/reports/ticket43/smoke.json` | 真实库 + 600000.SH 冒烟证据 |

### 状态机

```
PendingNew -> New | Rejected | Canceled
New        -> PartiallyFilled | Filled | Canceled | Rejected
PartiallyFilled -> PartiallyFilled | Filled | Canceled | Rejected
Filled / Rejected / Canceled -> 终态（任何迁移均非法）
```

- 非法迁移不改变订单状态，写入一条 `accepted=false` 的迁移审计后抛
  `IllegalTransitionError`。
- 每次合法迁移同步 upsert `trading_order` 并追加 `trading_order_transition`。
- `apply_gateway_order` 把撮合/网关订单状态同步进 OMS；成交按
  `filled_quantity` 增量登记，重复同步不会重复计数，均价按增量加权。
- 超时：活动订单（PendingNew/New/PartiallyFilled）自最后一次状态变更起空闲
  ≥30 秒告警一次，写入 `timeout_alerted_at`；后续成交/撤单会清除告警标记。
  告警同时写日志并回调 `timeout_sink`。

### 五条盘前风控

| 规则 | 代码 | 默认阈值 | 说明 |
| --- | --- | --- | --- |
| 单笔占日均量 | `ORDER_ADV_LIMIT` | 1% | `quantity / avg_daily_volume` |
| 单票资产占比 | `STOCK_CONCENTRATION_LIMIT` | 5% | `(position_value + notional) / portfolio_value`，仅买入 |
| 行业权重偏离 | `INDUSTRY_DEVIATION_LIMIT` | 10% | 买入后行业权重与基准权重之差的绝对值 |
| 累计撤单率 | `CANCEL_RATE_LIMIT` | 20% | `canceled_orders / submitted_orders` |
| 当日回撤 | `DAILY_DRAWDOWN_LIMIT` | 2% | `max(0, -daily_return)` |

- 阈值全部来自 `RiskConfig`，用 `PreTradeRisk.from_config(config.risk)` 注入；
  `RiskLimits` 的默认值只是无配置时的兜底。
- 边界值按“等于上限放行”处理（1.00%、5%、10%、20%、2% 均通过）。
- 缺少评估输入时跳过对应规则并记录在 `RiskDecision.skipped`，不伪造通过。
- 拒绝原因结构化：`code / rule / limit / observed / message`，`to_dict()` 可直接落日志或返回前端。
- `OrderManager.screen_risk()` 只登记 `RiskAudit`，不写订单状态、不产生迁移，
  因此风控拒绝后原单保持拒绝前状态。

### 持久化

```sql
trading_order(order_id PK, symbol, side, quantity, price, state,
              filled_quantity, avg_price, reject_reason,
              timeout_alerted_at, created_at, updated_at)
trading_order_transition(id, order_id FK, from_state, to_state,
                         accepted, reason, occurred_at)
```

DDL 已应用到本地 PostgreSQL；`PgOmsStore` 直接读写两表，`InMemoryOmsStore`
用于仿真与单测。

## 测试

```
.venv/bin/python -m pytest tests/test_ticket43.py -q
25 passed

.venv/bin/python -m pytest -q
619 passed
```

覆盖：完整生命周期、非法迁移记录且状态不变、PendingNew 不能直达 Filled、
30 秒超时仅告警一次且重启后仍可见、活动重置超时计时、终态不告警、网关状态
同步不重复计数、Rejected/Canceled 同步、store 往返、重复/缺失订单；五条规则
各自命中、五条同时命中、全部边界值放行、累计撤单率（2/10、3/10、40/200、
41/200）、卖单跳过仓位/行业、缺失上下文跳过、自定义阈值、买入缺价格报错；
风控通过/拒绝均不改变订单状态。

## 真实数据冒烟

`data/reports/ticket43/smoke.json`（600000.SH，2026-10-30 收盘 10.02）：

- 20 日均量 78,756,620 股（parquet 存“手”，已 ×100 换算）
- 订单 1000 股：PendingNew → New → PartiallyFilled(400) → Filled(1000)，
  均价 10.0260；随后 Canceled 请求被拒并落一条 `accepted=false`
- 另一订单空闲 31 秒触发超时告警，落库 `timeout_alerted_at`
- 风控：10,000 股 / 500 万资产通过；2% ADV 大单同时命中五条规则
- 风控拒绝后订单仍为 PendingNew（`risk_state_unchanged=true`）
- 冒烟后库内：2 单、7 条迁移、1 条被拒迁移

## 限制

- `RiskAudit` 目前只保存在 `OrderManager` 内存中；风控结论的长期审计可在接入
  实盘网关（票 47）时随订单一起落库。
- 行业基准权重、持仓行业市值由调用方传入；组合层聚合尚未接入日终主链路。
