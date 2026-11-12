"""OpenAI 兼容的对话客户端（票 41 抽出，票 64 复用）。

只依赖标准库，不引入第三方 SDK；密钥只从调用方传入，不落日志。
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


@dataclass(frozen=True)
class ChatResult:
    """一次对话调用的结果与计费字段。"""

    text: str
    model: str
    latency_ms: int
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "model": self.model,
            "latency_ms": self.latency_ms,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }


class ChatClient:
    """最小 OpenAI 兼容 `/chat/completions` 客户端。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.deepseek.com",
        model: str = "deepseek-chat",
        timeout: float = 20.0,
        transport: Callable[[dict[str, Any]], str | bytes | dict[str, Any]] | None = None,
    ) -> None:
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = float(timeout)
        self._transport = transport

    def chat(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.2,
        max_tokens: int = 900,
        json_mode: bool = False,
    ) -> ChatResult:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        started = time.monotonic()
        payload = self._post(body)
        latency_ms = int((time.monotonic() - started) * 1000)
        choice = (payload.get("choices") or [{}])[0] or {}
        message = choice.get("message") or {}
        usage = payload.get("usage") or {}
        return ChatResult(
            text=str(message.get("content") or ""),
            model=str(payload.get("model") or self.model),
            latency_ms=latency_ms,
            prompt_tokens=_int_or_none(usage.get("prompt_tokens")),
            completion_tokens=_int_or_none(usage.get("completion_tokens")),
        )

    def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        if self._transport is not None:
            raw = self._transport(body)
            if isinstance(raw, dict):
                return raw
            return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        request = Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:  # noqa: S310 - 固定 https 端点
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise RuntimeError(f"连接失败：{exc.reason}") from exc


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
