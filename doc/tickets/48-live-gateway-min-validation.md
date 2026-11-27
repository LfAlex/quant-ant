# 48: LiveGateway（QMT/PTrade 骨架）+ 最小验证通道

**What to build:** `quant/trading/live.py` 定义 `LiveGateway` 与 `QmtGateway`/`PTradeGateway` 骨架：SDK 缺失时 `connect` 明确报 `GatewayUnavailable`，不伪造连接。最小验证通道模式：默认 dry-run、单笔上限 1 万元、每单人工二次确认、逐单复核记录。CLI 演练脚本。

**Blocked by:** 44

**Status:** done

- [x] SDK 缺失时报错信息包含安装/账户前置条件
- [x] dry-run 下所有下单只记录不发送
- [x] 人工二次确认不可绕过（无参数跳过）
- [x] 每单复核记录含操作者、时间、前后状态
- [x] 单测：dry-run 订单不触达网关

**执行备注：** 不在无账户环境写"已联调"结论。

## 实现

| 文件 | 内容 |
| --- | --- |
| `quant/trading/live.py` | `LiveGateway` 协议、QMT/PTrade 骨架、验证通道、复核记录与 JSONL 存储 |
| `quant/trading/__init__.py` | 对外导出 |
| `scripts/live_drill.py` | 演练 CLI（默认 dry-run，无跳过确认参数） |
| `tests/test_ticket48.py` | 23 条测试 |

## 网关骨架

`QmtGateway`（`sdk_module=xtquant.xttrader`）与 `PTradeGateway`
（`sdk_module=ptrade`）的 `connect()` 只做前置检查，任何情况下都不会进入
“已连接”状态：

| 情形 | 结果 |
| --- | --- |
| SDK 未安装 | `GatewayUnavailable`，消息含安装步骤与账户前置条件 |
| SDK 已装但缺 `account_id`/`QUANT_QMT_PATH` | `GatewayUnavailable`，列出缺失配置 |
| SDK 与账户均就绪 | `GatewayUnavailable`：适配器为骨架，尚未实现真实下单 |

`submit/cancel/query` 在未连接时抛 `NotConnectedError`，`heartbeat()` 返回
`False`，`status` 始终为 `disconnected`。`sdk_available()` 可供 CLI 展示探测结果。
QMT 前置条件明确要求 Windows、券商 miniQMT 客户端、程序化交易权限；
PTrade 要求券商托管环境与授权文件，本地 pip 无法直连。

## 最小验证通道

`ValidationChannel(gateway, dry_run=True, ...)`：

1. 订单校验（订单号/标的/方向/数量/限价/待成交状态）。
2. 金额校验：`限价 × 数量`；市价单必须给 `reference_price`，否则无法估值直接拒绝。
   上限固定 `MAX_VALIDATION_ORDER_VALUE = 10000` 元，构造参数不能上调。
3. 人工二次确认：打印操作者、订单、金额与模式，必须输入 `YES`；
   EOF、其他输入都视为取消。API 只接受可调用 `confirmer`，传入布尔值直接
   `TypeError`；CLI 没有 `--yes` 等跳过参数。
4. `dry_run=True`：写出复核记录后返回，**不读取网关状态、不调用任何网关方法**。
5. `dry_run=False`：确认后调用 `gateway.submit`；成功记 `sent`，异常记
   `submit_failed` 后原样抛出。

## 复核记录

`OrderReview` 逐单写入 JSONL（默认 `data/live/reviews.jsonl`），字段：

| 字段 | 说明 |
| --- | --- |
| `review_id` / `order_id` | 复核号 / 订单号 |
| `operator` | 操作者（显式参数 / `QUANT_OPERATOR` / 系统用户） |
| `requested_at` / `confirmed_at` | 申请时间 / 人工确认时间（UTC，ISO 8601） |
| `decision` | `dry_run_recorded` / `sent` / `rejected_limit` / `rejected_by_operator` / `rejected_missing_price` / `submit_failed` |
| `gateway_touched` | 是否真正调用过网关 |
| `before_state` / `after_state` | 网关状态、订单状态、数量、成交量、价格；异常时含 `error` |
| `order_value` / `reason` | 估值与原因 |

JSONL 逐行追加并 `fsync`；写入失败抛 `ReviewLogError`，不静默丢弃审计。

## CLI

```bash
# 默认 dry-run；必须交互输入 YES
.venv/bin/python -m scripts.live_drill \
  --gateway qmt --symbol 600519.SH --quantity 100 --price 50.00 \
  --operator qoder-drill --reviews data/live/reviews.jsonl

# 尝试连接（缺 SDK/账户/适配器时打印前置条件并退出 2）
.venv/bin/python -m scripts.live_drill ... --live
```

## 测试

```
.venv/bin/python -m pytest tests/test_ticket48.py -q
23 passed
.venv/bin/python -m pytest -q
723 passed
```

覆盖：QMT/PTrade 缺 SDK 的前置条件文案、SDK 已装缺账户、SDK+账户仍不伪造连接、
协议结构匹配、dry-run 零网关调用、限额边界（10000 允许 / 10010 拒绝且不弹确认）、
确认拒绝、市价单缺参考价、实盘提交成功/失败审计、实盘必须注入网关、
布尔参数无法绕过确认、限额不可上调、空操作者、非法订单不落记录、
JSONL 记录往返、CLI 无 `--yes`、CLI dry-run 与拒绝路径。

## 演练结果

- dry-run：600519.SH 100 股 @ 50.00（5000 元），输入 `YES` 后写
  `decision=dry_run_recorded`、`gateway_touched=false`，订单状态保持 `pending`；
  超过 1 万元的 1500×100 订单在确认前即被拒绝并落 `rejected_limit`。
- `--live`：本机无 xtquant，`connect()` 输出“缺少 SDK xtquant.xttrader”及
  5 条安装/账户前置条件，退出码 2。

当前环境无 QMT/PTrade 账户，**未联调**；骨架不会产生任何真实委托。

## 限制

- QMT/PTrade 真实下单、查询、撤单、心跳未实现，只有前置检查与错误路径。
- 复核记录为本地 JSONL；未接入 PG 审计表或双人复核审批流。
- 采用限价/参考价估值，未含手续费、滑点与账户可用资金校验；
  这些由盘前风控（票 43）与后续实盘适配器负责。
- 人工确认是单次 `YES` 输入，未实现短信/硬件令牌等强二次认证。
