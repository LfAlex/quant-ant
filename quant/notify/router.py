"""按事件类型路由到多个通道，单通道失败隔离。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from quant.core.logger import logger
from quant.notify.base import Channel, ChannelResult, NotifyMessage
from quant.notify.store import NotifyLog

KINDS = ("report", "alert", "system_error")


@dataclass
class NotifyReport:
    kind: str
    results: list[ChannelResult] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    deduped: bool = False

    @property
    def ok(self) -> bool:
        return not self.deduped and all(item.ok for item in self.results) and bool(self.results)

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "ok": self.ok,
            "deduped": self.deduped,
            "skipped": list(self.skipped),
            "results": [item.to_dict() for item in self.results],
        }


class NotifyRouter:
    def __init__(
        self,
        channels: Iterable[Channel],
        routes: Mapping[str, Sequence[str]] | None = None,
        *,
        log: NotifyLog | None = None,
        dedupe: bool = True,
    ) -> None:
        self._channels = {channel.name: channel for channel in channels}
        self._routes = {name: tuple(names) for name, names in (routes or {}).items()}
        self._log = log
        self._dedupe = dedupe
        for kind, names in self._routes.items():
            for name in names:
                if name not in self._channels:
                    logger.warning("通知路由 {} 引用了未配置通道 {}，已忽略", kind, name)

    @property
    def channel_names(self) -> list[str]:
        return sorted(self._channels)

    @property
    def explicit_routes(self) -> dict[str, tuple[str, ...]]:
        return dict(self._routes)

    def channel(self, name: str) -> Channel:
        return self._channels[name]

    def describe(self) -> list[dict[str, str]]:
        """已配置通道的脱敏描述：只露目标 host，不露 token/query。"""
        from urllib.parse import urlsplit

        items: list[dict[str, str]] = []
        for name in self.channel_names:
            channel = self._channels[name]
            target = ""
            url = getattr(channel, "webhook", None) or getattr(channel, "url", None)
            if url:
                target = urlsplit(str(url)).netloc
            elif name == "email":
                target = str(getattr(channel, "host", ""))
            elif name == "telegram":
                target = "api.telegram.org"
            items.append({"name": name, "target": target})
        return items

    def resolve(self, kind: str) -> list[str]:
        if self._routes:
            names = self._routes.get(kind)
            if names is None and kind == "alert":
                names = self._routes.get("report")
            if names is None and kind == "system_error":
                names = self._routes.get("alert", self._routes.get("report"))
            if names is None:
                return []
        else:
            names = tuple(self._channels)
        return [name for name in names if name in self._channels]

    def send(
        self,
        message: NotifyMessage,
        *,
        channels: Sequence[str] | None = None,
    ) -> NotifyReport:
        """按 kind 路由投递；channels 显式给出时只走这些通道（订阅优先）。"""
        if channels is None:
            names = self.resolve(message.kind)
        else:
            names = [name for name in channels if name in self._channels]
        if not names:
            return NotifyReport(kind=message.kind)

        key = message.content_key()
        if self._dedupe and self._log is not None and not self._log.try_claim(message.kind, key):
            return NotifyReport(kind=message.kind, skipped=names, deduped=True)

        results: list[ChannelResult] = []
        for name in names:
            try:
                results.append(self._channels[name].send(message))
            except Exception as exc:  # noqa: BLE001 - 单通道异常不扩散
                logger.error("通知通道 {} 发送异常：{}", name, exc)
                results.append(ChannelResult(name, False, f"{type(exc).__name__}: {exc}"))

        if self._dedupe and self._log is not None:
            try:
                self._log.record(message.kind, key, names, results)
            except Exception as exc:  # noqa: BLE001 - 留痕失败不影响投递结果
                logger.error("notify_log 写入失败：{}", exc)
        return NotifyReport(kind=message.kind, results=results)


def build_router(settings, *, conn=None) -> NotifyRouter:
    """从 Settings 构造通道与路由；未配置的通道静默跳过。"""
    from quant.notify.channels import build_channel
    from quant.notify.store import InMemoryNotifyLog, PgNotifyLog

    channels = []
    configs = {
        "dingtalk": {"webhook": settings.dingtalk_webhook_url, "secret": settings.dingtalk_secret},
        "wecom": {"webhook": settings.wecom_webhook_url},
        "feishu": {"webhook": settings.feishu_webhook_url, "secret": settings.feishu_secret},
        "telegram": {
            "bot_token": settings.telegram_bot_token,
            "chat_id": settings.telegram_chat_id,
        },
        "email": {
            "smtp": {
                "host": settings.smtp_host,
                "port": settings.smtp_port,
                "user": settings.smtp_user,
                "password": settings.smtp_password,
                "sender": settings.notify_email_from or settings.smtp_user,
                "recipients": settings.notify_email_to,
                "use_ssl": settings.smtp_use_ssl,
                "starttls": settings.smtp_starttls,
            }
        },
        "webhook": {"webhook": settings.notify_webhook_url},
    }
    for name, kwargs in configs.items():
        try:
            channels.append(build_channel(name, **kwargs))
        except ValueError as exc:
            logger.debug("通知通道 {} 跳过：{}", name, exc)

    log = PgNotifyLog(conn) if conn is not None else InMemoryNotifyLog()
    return NotifyRouter(
        channels,
        settings.notify_routes or None,
        log=log,
        dedupe=settings.notify_dedupe,
    )
