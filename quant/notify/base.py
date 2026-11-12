"""通知消息、通道协议与结果类型。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol


@dataclass(frozen=True)
class NotifyMessage:
    """一次待投递的通知。`dedupe_key` 缺省时由内容派生。"""

    kind: str
    title: str
    text: str
    trade_date: date | None = None
    dedupe_key: str | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)

    def content_key(self) -> str:
        raw = self.dedupe_key or f"{self.trade_date or ''}|{self.title}|{self.text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def body(self) -> str:
        return f"{self.title}\n{self.text}" if self.title else self.text


@dataclass(frozen=True)
class ChannelResult:
    channel: str
    ok: bool
    detail: str = ""
    latency_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "ok": self.ok,
            "detail": self.detail,
            "latency_ms": self.latency_ms,
        }


class Channel(Protocol):
    name: str

    def send(self, message: NotifyMessage) -> ChannelResult: ...


class NotifyError(Exception):
    """通道配置或投递失败。"""
