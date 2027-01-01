"""通知通道：钉钉、企业微信、飞书、Telegram、邮件、通用 webhook。

全部使用标准库，5 秒级超时；通道失败只返回 `ChannelResult(ok=False)`，不向上抛。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import smtplib
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from email.message import EmailMessage
from typing import Any
from urllib.request import Request, urlopen

from quant.core.logger import logger
from quant.notify.base import ChannelResult, NotifyMessage
from quant.notify.card import dingtalk_card, image_payload

Post = Callable[[str, Mapping[str, Any], float], tuple[int, Mapping[str, Any]]]
Clock = Callable[[], float]
SmtpFactory = Callable[[str, int, float, bool], Any]

_QUERY_RE = re.compile(r"(?i)([?&](?:token|access_token|key|secret)=)[^&]+")
_BOT_TOKEN_RE = re.compile(r"(bot)\d+:[A-Za-z0-9_-]+")


def redact(text: str) -> str:
    """日志/错误详情脱敏：查询串密钥与 Telegram bot token。"""
    text = _QUERY_RE.sub(r"\1***", text)
    return _BOT_TOKEN_RE.sub(r"\1***", text)


def post_json(
    url: str, payload: Mapping[str, Any], timeout: float
) -> tuple[int, Mapping[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(request, timeout=timeout) as response:  # noqa: S310
        status = int(getattr(response, "status", 200))
        body = response.read().decode("utf-8", errors="replace")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        parsed = {}
    return status, parsed if isinstance(parsed, Mapping) else {}


def dingtalk_signed_url(webhook: str, secret: str, timestamp_ms: int) -> str:
    string_to_sign = f"{timestamp_ms}\n{secret}"
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha256)
    sign = urllib.parse.quote_plus(base64.b64encode(digest.digest()))
    sep = "&" if "?" in webhook else "?"
    return f"{webhook}{sep}timestamp={timestamp_ms}&sign={sign}"


def feishu_signature(secret: str, timestamp_s: int) -> str:
    # 飞书自定义机器人：key = "{timestamp}\n{secret}"，消息体为空
    string_to_sign = f"{timestamp_s}\n{secret}"
    digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256)
    return base64.b64encode(digest.digest()).decode("utf-8")


class _BaseChannel:
    name = "base"

    def __init__(self, timeout: float = 5.0, *, post: Post = post_json) -> None:
        self.timeout = timeout
        self._post = post

    def _call(self, url: str, payload: Mapping[str, Any]) -> tuple[int, Mapping[str, Any]]:
        started = time.monotonic()
        try:
            status, parsed = self._post(url, payload, self.timeout)
        except Exception as exc:  # noqa: BLE001 - 单通道失败不能打断其余通道
            latency = int((time.monotonic() - started) * 1000)
            detail = redact(f"{type(exc).__name__}: {exc}")
            return 0, {"__error__": detail, "__latency_ms__": latency}
        if "__latency_ms__" not in parsed:
            parsed = dict(parsed)
            parsed["__latency_ms__"] = int((time.monotonic() - started) * 1000)
        return status, parsed


class DingTalkChannel(_BaseChannel):
    name = "dingtalk"

    def __init__(
        self,
        webhook: str,
        secret: str | None = None,
        timeout: float = 5.0,
        *,
        post: Post = post_json,
        clock: Clock = time.time,
    ) -> None:
        super().__init__(timeout, post=post)
        self.webhook = webhook
        self.secret = secret
        self._clock = clock

    def send(self, message: NotifyMessage) -> ChannelResult:
        url = self.webhook
        if self.secret:
            url = dingtalk_signed_url(url, self.secret, int(self._clock() * 1000))
        card = dingtalk_card(message.title, message.body())
        if card:
            status, parsed = self._call(url, card)
            if status == 200 and parsed.get("errcode") == 0:
                return ChannelResult(self.name, True, "", int(parsed.get("__latency_ms__", 0)))
        payload = {"msgtype": "text", "text": {"content": message.body()}}
        status, parsed = self._call(url, payload)
        latency = int(parsed.get("__latency_ms__", 0))
        if "__error__" in parsed:
            return ChannelResult(self.name, False, str(parsed["__error__"]), latency)
        ok = status == 200 and int(parsed.get("errcode", -1)) == 0
        return ChannelResult(
            self.name,
            ok,
            "" if ok else redact(str(parsed.get("errmsg", parsed))),
            latency,
        )


class WeComChannel(_BaseChannel):
    name = "wecom"

    def __init__(self, webhook: str, timeout: float = 5.0, *, post: Post = post_json) -> None:
        super().__init__(timeout, post=post)
        self.webhook = webhook

    def send(self, message: NotifyMessage) -> ChannelResult:
        content = f"**{message.title}**\n{message.text}" if message.title else message.text
        card = image_payload(content)
        if card:
            status, parsed = self._call(self.webhook, card)
            if status == 200 and parsed.get("errcode") == 0:
                return ChannelResult(self.name, True, "", int(parsed.get("__latency_ms__", 0)))
        status, parsed = self._call(
            self.webhook, {"msgtype": "markdown", "markdown": {"content": content}}
        )
        latency = int(parsed.get("__latency_ms__", 0))
        if "__error__" in parsed:
            return ChannelResult(self.name, False, str(parsed["__error__"]), latency)
        ok = status == 200 and int(parsed.get("errcode", -1)) == 0
        return ChannelResult(
            self.name,
            ok,
            "" if ok else redact(str(parsed.get("errmsg", parsed))),
            latency,
        )


class FeishuChannel(_BaseChannel):
    name = "feishu"

    def __init__(
        self,
        webhook: str,
        secret: str | None = None,
        timeout: float = 5.0,
        *,
        post: Post = post_json,
        clock: Clock = time.time,
    ) -> None:
        super().__init__(timeout, post=post)
        self.webhook = webhook
        self.secret = secret
        self._clock = clock

    def send(self, message: NotifyMessage) -> ChannelResult:
        payload: dict[str, Any] = {
            "msg_type": "text",
            "content": {"text": message.body()},
        }
        if self.secret:
            timestamp = int(self._clock())
            payload["timestamp"] = str(timestamp)
            payload["sign"] = feishu_signature(self.secret, timestamp)
        status, parsed = self._call(self.webhook, payload)
        latency = int(parsed.get("__latency_ms__", 0))
        if "__error__" in parsed:
            return ChannelResult(self.name, False, str(parsed["__error__"]), latency)
        code = parsed.get("code", parsed.get("StatusCode", parsed.get("status_code", -1)))
        ok = status == 200 and int(code) == 0
        return ChannelResult(
            self.name,
            ok,
            "" if ok else redact(str(parsed.get("msg", parsed))),
            latency,
        )


class TelegramChannel(_BaseChannel):
    name = "telegram"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout: float = 5.0,
        *,
        post: Post = post_json,
    ) -> None:
        super().__init__(timeout, post=post)
        self.bot_token = bot_token
        self.chat_id = chat_id

    def send(self, message: NotifyMessage) -> ChannelResult:
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": message.body(),
            "disable_web_page_preview": True,
        }
        status, parsed = self._call(url, payload)
        latency = int(parsed.get("__latency_ms__", 0))
        if "__error__" in parsed:
            return ChannelResult(self.name, False, str(parsed["__error__"]), latency)
        ok = status == 200 and bool(parsed.get("ok"))
        return ChannelResult(
            self.name,
            ok,
            "" if ok else redact(str(parsed.get("description", parsed))),
            latency,
        )


def _default_smtp(host: str, port: int, timeout: float, use_ssl: bool) -> Any:
    if use_ssl:
        return smtplib.SMTP_SSL(host, port, timeout=timeout)
    return smtplib.SMTP(host, port, timeout=timeout)


class EmailChannel(_BaseChannel):
    name = "email"

    def __init__(
        self,
        host: str,
        sender: str,
        recipients: Sequence[str],
        *,
        port: int = 465,
        user: str | None = None,
        password: str | None = None,
        use_ssl: bool = True,
        starttls: bool = False,
        timeout: float = 10.0,
        smtp_factory: SmtpFactory = _default_smtp,
    ) -> None:
        super().__init__(timeout)
        self.host = host
        self.port = port
        self.sender = sender
        self.recipients = tuple(recipients)
        self.user = user
        self.password = password
        self.use_ssl = use_ssl
        self.starttls = starttls
        self._smtp_factory = smtp_factory

    def send(self, message: NotifyMessage) -> ChannelResult:
        started = time.monotonic()
        email = EmailMessage()
        email["Subject"] = message.title or "quant-ant 通知"
        email["From"] = self.sender
        email["To"] = ", ".join(self.recipients)
        email.set_content(message.text)
        try:
            server = self._smtp_factory(self.host, self.port, self.timeout, self.use_ssl)
            with server as conn:
                if self.starttls and not self.use_ssl:
                    conn.starttls()
                if self.user:
                    conn.login(self.user, self.password or "")
                conn.send_message(email)
        except Exception as exc:  # noqa: BLE001
            latency = int((time.monotonic() - started) * 1000)
            return ChannelResult(self.name, False, redact(f"{type(exc).__name__}: {exc}"), latency)
        return ChannelResult(self.name, True, "", int((time.monotonic() - started) * 1000))


class WebhookChannel(_BaseChannel):
    name = "webhook"

    def __init__(
        self,
        url: str,
        timeout: float = 5.0,
        *,
        headers: Mapping[str, str] | None = None,
        post: Post = post_json,
    ) -> None:
        super().__init__(timeout, post=post)
        self.url = url
        self.headers = dict(headers or {})

    def send(self, message: NotifyMessage) -> ChannelResult:
        payload = {
            "kind": message.kind,
            "title": message.title,
            "text": message.text,
            "trade_date": message.trade_date.isoformat() if message.trade_date else None,
        }
        status, parsed = self._call(self.url, payload)
        latency = int(parsed.get("__latency_ms__", 0))
        if "__error__" in parsed:
            return ChannelResult(self.name, False, str(parsed["__error__"]), latency)
        ok = 200 <= status < 300
        return ChannelResult(self.name, ok, "" if ok else f"HTTP {status}", latency)


def build_channel(
    name: str,
    *,
    webhook: str | None = None,
    secret: str | None = None,
    bot_token: str | None = None,
    chat_id: str | None = None,
    smtp: Mapping[str, Any] | None = None,
    timeout: float = 5.0,
) -> _BaseChannel:
    """按名字构造通道；配置不全时抛 `ValueError`，由工厂跳过。"""
    if name == "dingtalk":
        if not webhook:
            raise ValueError("dingtalk 缺少 webhook")
        return DingTalkChannel(webhook, secret, timeout)
    if name == "wecom":
        if not webhook:
            raise ValueError("wecom 缺少 webhook")
        return WeComChannel(webhook, timeout)
    if name == "feishu":
        if not webhook:
            raise ValueError("feishu 缺少 webhook")
        return FeishuChannel(webhook, secret, timeout)
    if name == "telegram":
        if not bot_token or not chat_id:
            raise ValueError("telegram 缺少 bot_token/chat_id")
        return TelegramChannel(bot_token, chat_id, timeout)
    if name == "email":
        config = dict(smtp or {})
        if not config.get("host") or not config.get("sender") or not config.get("recipients"):
            raise ValueError("email 缺少 smtp host/sender/recipients")
        return EmailChannel(
            host=str(config["host"]),
            sender=str(config["sender"]),
            recipients=tuple(config["recipients"]),
            port=int(config.get("port", 465)),
            user=config.get("user"),
            password=config.get("password"),
            use_ssl=bool(config.get("use_ssl", True)),
            starttls=bool(config.get("starttls", False)),
            timeout=timeout,
        )
    if name == "webhook":
        if not webhook:
            raise ValueError("webhook 缺少 url")
        return WebhookChannel(webhook, timeout)
    raise ValueError(f"未知通道 {name!r}")


def _log_skip(name: str, exc: Exception) -> None:
    logger.warning("通知通道 {} 未启用：{}", name, exc)
