# 42: TradeGateway 协议 + PaperGateway 仿真

**What to build:** `quant/trading/gateway.py` 定义 `TradeGateway`（connect/submit/cancel/query/heartbeat）；`PaperGateway` 复用回测撮合器实现本地仿真，支持滑点、部分成交、随机拒单/断线注入。账户与持仓从 `quant/account.py` 持久化。默认 dry-run。

**Blocked by:** 41

**Status:** done

- [x] 协议与仿真网关实现，接口错误有明确异常
- [x] 随机失败注入可复现（按种子）
- [x] 下单→成交/拒绝→持仓更新闭环
- [x] 断线后 30 秒内进入暂停态
- [x] 单测覆盖部分成交、重复提交、撤单竞态

**执行备注：** 真实券商 SDK 不在本票范围；接口需可替换。

## 实现

| 模块 | 内容 |
|---|---|
| `quant/trading/gateway.py` | `TradeGateway` 协议；`PaperGateway`；`GatewayStatus`；异常层级；`default_market_rules` |
| `quant/trading/__init__.py` | 对外导出协议、网关与异常 |
| `quant/matcher.py` | `Order` 新增可选 `reject_reason`，记录网关/账户拒单原因 |

### 协议

`connect / submit / cancel / query / heartbeat` 五个方法；`PaperGateway` 通过 `runtime_checkable` 协议检查，真实券商适配器可同接口替换。

### 仿真语义

- 撮合复用 `Matcher`：涨跌停顺延、停牌拒绝、退市强平、参与率上限部分成交。
- 滑点：成交价按买卖方向叠加 `slippage`（默认 0.1%），四舍五入到分。
- 费用：默认 SH/SZ/创业板/科创板/北交所费率，佣金最低 5 元、卖出印花税、沪市过户费。
- 账户：每笔增量成交构造合成订单交给 `Account.process_order`，避免部分成交重复累计；T+1 由账户层拒绝。
- 订单状态：`PENDING / PARTIAL / FILLED / REJECTED / CANCELLED / DEFERRED`；部分成交挂在 `open_orders`，下一次 `on_bar` 继续撮合。
- 默认 `dry_run=True`，只写本地状态，不连接任何券商。

### 失败注入与暂停

- `seed` + `reject_probability` / `disconnect_probability` 控制随机拒单与断线；同一 seed 序列可复现。
- 断线注入：提交时抛 `GatewayPausedError`，网关进入 `PAUSED`，后续 submit/query 均被拒绝。
- 心跳：`heartbeat(ok=False)` 立即暂停；`check_health()` 在超过 `heartbeat_timeout_seconds=30` 秒时转 `PAUSED`；`heartbeat()` 成功可恢复。
- 异常：`NotConnectedError`、`GatewayPausedError`、`DuplicateOrderError`、`OrderNotFoundError`、`CancelRejectedError`、`InvalidOrderError`。

### 持久化

- 默认快照 `data/paper/{account_id}.json`（可传 `state_path=None` 关闭），原子写入。
- 内容含现金、持仓、可用数量、成本、交易历史、订单与未完成订单；`connect()` 自动恢复。
- 快照失败只静默跳过，不阻断仿真交易。

## 验证

- `tests/test_ticket42.py` **18 项通过**：协议、全额成交、缺 bar 挂单后成交、部分成交续撮、T+1 卖出与同日落单拒绝、重复提交、撤单与成交竞态、非法参数、随机拒单可复现、随机断线、30 秒心跳超时、DataFrame 行情、状态快照恢复、板块规则。
- `ruff check` 通过。
- 真实行情冒烟（`600000.SH`，2026-10-29/30 未复权日线）：
  - 买入 1,000 股，成交价 10.00，状态 `filled`；
  - 次日卖出 1,000 股，成交价 10.01，状态 `filled`；
  - 账户现金 999,994.59 元（含佣金/印花税/过户费），持仓归零，交易历史 2 笔；
  - 快照落盘 `data/paper/ticket42-smoke.json`。
