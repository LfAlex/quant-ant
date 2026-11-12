# 60: 通知平台（W2：多通道路由 + 失败隔离 + 去重）

**What to build:** 把现在只有钉钉文本出口的 `quant/pipeline/notify.py` 升级成可路由的通知平台：
一个事件（日报 / 告警 / 系统错误）可以投递到多个通道（钉钉签名机器人、企业微信、飞书、Telegram、
邮件、通用 webhook），**单通道失败不影响其余通道，也不把日终链路打成 failed**；同一事件在同一进程
与同一次运行里只发一次，并把每次投递结果留痕。内容生产不归本票——日报正文来自票 61，本票只负责
"把给定文本可靠地送到配置的通道"。

**Blocked by:** 23（日终链路与告警出口）

**Status:** done（2026-11-12；核心通道/路由/去重/API 已落地并测；真实 webhook 因本机未配置未发送）

## 背景与吸收来源

参考 `ZhuLinsen/daily_stock_analysis` 的通知层：多通道并存、按报告/告警/错误三类路由、单通道失败
隔离、进程内去重、Web 端一键测试通道。我们不吸收它的 GitHub Actions / 赞助商网关部分。

现状（2026-11-12）：

| 位置 | 现状 |
|---|---|
| `quant/pipeline/notify.py` | 只有一个 `DingTalkNotifier.send(webhook, text)` + 测试用 `RecordingNotifier` |
| `quant/pipeline/backend.py:472` `delivery()` | 只写快照，不发通知 |
| `quant/pipeline/daily.py` | `PipelineSettings.alert_webhook_url / strategy_webhooks / notify_on_success` 已有，但只支持钉钉文本 |
| `scripts/run_pipeline.py:69`、`scripts/check_freshness.py:88` | 直接构造 `DingTalkNotifier` |
| `quant/core/config.py` | 只有 `dingtalk_webhook_url` |

## 改动点

### 1. 新包 `quant/notify/`

| 模块 | 内容 |
|---|---|
| `base.py` | `NotifyMessage(kind, title, text, trade_date, dedupe_key=None, meta={})`；`ChannelResult(channel, ok, detail, latency_ms)`；`Channel` Protocol：`name` + `send(msg) -> ChannelResult` |
| `channels.py` | `DingTalkChannel`（可选加签：timestamp + HMAC-SHA256(secret) 拼进 URL）、`WeComChannel`（markdown 消息）、`FeishuChannel`（自定义机器人签名）、`TelegramChannel`（bot token + chat_id）、`EmailChannel`（SMTP，支持 SSL/STARTTLS）、`WebhookChannel`（JSON 体可配） |
| `router.py` | `NotifyRouter(channels, routes, log)`：按 `kind → [通道名]` 路由；逐通道调用、捕获异常、汇总 `NotifyReport`；`dedupe=True` 时用 `NotifyLog` 判重 |
| `store.py` | `NotifyLog` Protocol + `InMemoryNotifyLog`（测试/无库）+ `PgNotifyLog`（`notify_log` 表，`UNIQUE(kind, dedupe_key)`） |
| `__init__.py` | 导出 router / channels / 两个 notifier 兼容类 |

- `DingTalkNotifier` **保留原名与原签名**，内部委托 `DingTalkChannel`（不配 secret 时行为不变），
  `RecordingNotifier` 同样保留，避免动票 23/24/33/54 的测试与脚本。
- 所有通道使用 `urllib` / `smtplib` 标准库（与现有代码一致），超时默认 5 秒；
  **不引入新第三方依赖**。

### 2. 配置（`quant/core/config.py` + `.env.example`）

| 字段 | 环境变量 | 说明 |
|---|---|---|
| `dingtalk_secret` | `QUANT_DINGTALK_SECRET` | 钉钉加签密钥（留空=普通 webhook） |
| `feishu_webhook_url` / `feishu_secret` | `QUANT_FEISHU_WEBHOOK_URL` / `QUANT_FEISHU_SECRET` | 飞书自定义机器人 |
| `wecom_webhook_url` | `QUANT_WECOM_WEBHOOK_URL` | 企业微信群机器人 |
| `telegram_bot_token` / `telegram_chat_id` | 同名 | Telegram |
| `smtp_host/port/user/password/from`、`notify_email_to` | `QUANT_SMTP_*`、`QUANT_NOTIFY_EMAIL_TO` | 邮件通道；密码只读环境 |
| `notify_routes` | `QUANT_NOTIFY_ROUTES` | JSON：`{"report":["dingtalk","feishu"],"alert":["dingtalk"],"system_error":["email"]}` |
| `notify_dedupe` | `QUANT_NOTIFY_DEDUPE` | 默认 1；关闭仅用于排障 |

路由默认值：`report → 所有已配置通道`；`alert / system_error → 配置了 `alert` 的通道，未配置则回落到 report 的通道`。
未知通道名在启动时告警并忽略，不让链路崩。

### 3. 接入日终链路

- `PipelineSettings` 增加 `notify_routes` 透传；`delivery()` 组装快照摘要文本（票 61 之后改为决策报告正文），
  调 `NotifyRouter.send(kind="report")`。
- 告警路径（步骤重试/降级）改为 `kind="alert"`；调度器异常改为 `kind="system_error"`。
- `notify_on_success=False` 时仍只在降级/失败时发；`True` 时额外发成功摘要。
- 发送失败只把 `ChannelResult` 写进步骤 detail（`warn`），**不重试整条链路、不重复投递**。

### 4. DDL（`scripts/bootstrap_db.sql` 末尾追加）

```sql
CREATE TABLE IF NOT EXISTS notify_log (
  id          bigserial PRIMARY KEY,
  kind        varchar(24) NOT NULL,        -- report/alert/system_error
  dedupe_key  varchar(128) NOT NULL,       -- trade_date + 内容 hash / 事件 key
  channels    jsonb NOT NULL DEFAULT '[]'::jsonb,
  results     jsonb NOT NULL DEFAULT '[]'::jsonb,  -- [{"channel","ok","detail"}]
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, dedupe_key)
);
```

### 5. API（`quant/api/app.py` + `schemas.py`）

- `GET /api/notify/channels`：返回**已配置**通道名 + 脱敏地址（只露 host，token/query 一律打码），
  不回传任何密钥。
- `POST /api/notify/test` `{ "channel": "dingtalk" }`：只允许**配置里的通道名**，发一条固定测试消息；
  返回 `ChannelResult`。不接受任意 URL（避免被当成 SSRF 跳板）。

## 非目标

- 不做消息模板语言、不做富卡片排版（文本/markdown 足够；决策报告结构在票 61）。
- 不做跨运行重试队列/死信；同一进程内去重 + `notify_log` 留痕即可。
- 不把通知接入交易/回测路径。

## 验收

- [x] 未配置任何通道：`delivery` 正常返回、零网络调用，`results=[]`
- [x] 一个通道抛异常/超时：其余通道仍成功；步骤状态为 `warn` 而非 `failed`
- [x] 钉钉加签与飞书签名按固定时间戳单测对上已知向量；不加签时 payload 与现状一致
- [x] 同 `(kind, dedupe_key)` 在同一进程重复发送只投递一次；`notify_log` 可查；去重关闭时每次发
- [x] `GET /api/notify/channels` 响应与日志中不出现 token/密码/完整 webhook
- [x] `POST /api/notify/test` 拒绝未配置通道名（4xx）且不对外发起请求
- [x] 现有 `tests/test_ticket23.py`、`test_ticket24.py`、`test_ticket33.py`、`test_ticket54.py` **不改即过**
- [x] 新增 `tests/test_ticket60_notify.py`：路由、失败隔离、去重、签名、脱敏、API（全部离线）
- [ ] 真实钉钉 webhook（若本机 `.env` 已配置）手工发一条测试消息，结果写回本票；无配置则记录"未验证"

## 实现（2026-11-12）

| 模块 | 内容 |
|---|---|
| `quant/notify/base.py` | `NotifyMessage`（`content_key` = sha256(日期+标题+正文/自定义 key)）、`ChannelResult`、`Channel` 协议 |
| `quant/notify/channels.py` | 钉钉（加签）、企业微信 markdown、飞书（timestamp+sign）、Telegram、SMTP 邮件、通用 webhook；`redact()` 屏蔽 token/查询串 |
| `quant/notify/router.py` | `NotifyRouter`：`kind → 通道名` 路由、逐通道异常隔离、`notify_log` 判重；`build_router(settings)` 从配置装配 |
| `quant/notify/store.py` | `NotifyLog` 协议 + `InMemoryNotifyLog` + `PgNotifyLog`（`UNIQUE(kind, dedupe_key)`） |
| `quant/pipeline/daily.py` | 新增 `notify_router` 注入；告警走 `kind=alert`、成功摘要走 `kind=report`；未注入时原 `Notifier` 行为不变 |
| `scripts/run_pipeline.py` / `run_scheduler.py` | 用 `build_router(settings, conn=conn)` 装配；`--webhook` 覆盖时只发该钉钉地址 |
| `quant/api/app.py` | `GET /api/notify/channels`（脱敏）、`POST /api/notify/test`（只接受已配置通道名） |
| `quant/core/config.py` / `.env.example` | 各通道、路由、去重开关；密钥只读环境 |
| `scripts/bootstrap_db.sql` | `notify_log` 表 |

### 验证

- `tests/test_ticket60_notify.py` **20 项通过**；`test_ticket23/24/25/33/54` 联合 **102 项通过**，未改动既有测试。
- ruff check / ruff format 通过。
- 真实库（本机 PG）：`PgNotifyLog` 首次 claim 写入，第二次同 key 返回 `deduped=True`；
  `notify_log.channels = ["fake"]`、`results[0].ok=true` 读回正确（真 jsonb，非替身）。
- 未验证项：本机 `.env` 未配置任何 webhook，真实外部投递未发生；配置后可用
  `POST /api/notify/test` 逐通道验证。
