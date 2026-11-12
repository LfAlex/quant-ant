"""通知平台：多通道路由、失败隔离、去重与留痕（票 60）。"""

from quant.notify.base import Channel, ChannelResult, NotifyError, NotifyMessage
from quant.notify.channels import (
    DingTalkChannel,
    EmailChannel,
    FeishuChannel,
    TelegramChannel,
    WebhookChannel,
    WeComChannel,
    build_channel,
)
from quant.notify.router import KINDS, NotifyReport, NotifyRouter, build_router
from quant.notify.store import InMemoryNotifyLog, NotifyLog, PgNotifyLog

__all__ = [
    "KINDS",
    "Channel",
    "ChannelResult",
    "DingTalkChannel",
    "EmailChannel",
    "FeishuChannel",
    "InMemoryNotifyLog",
    "NotifyError",
    "NotifyLog",
    "NotifyMessage",
    "NotifyReport",
    "NotifyRouter",
    "PgNotifyLog",
    "TelegramChannel",
    "WeComChannel",
    "WebhookChannel",
    "build_channel",
    "build_router",
]
