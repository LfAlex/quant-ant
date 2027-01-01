"""Explicit ordered providers for explanations, analyses and agent tool calls."""

import os
import time
from typing import Any
from urllib.parse import urlsplit

from quant.llm.client import ChatClient, ChatResult


def providers() -> list[str]:
    return [
        name.strip() for name in os.getenv("QUANT_LLM_PROVIDERS", "").split(",") if name.strip()
    ]


class RoutedChat(ChatClient):
    def complete(self, messages: list[dict[str, Any]], **options: Any) -> ChatResult:
        order = providers()
        if not order:
            return super().complete(messages, **options)
        deadline = time.monotonic() + self.timeout
        for index, name in enumerate(order):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if name == "deepseek":
                key, url, model = self.api_key, self.base_url, self.model
            elif name == "compatible":
                key = os.getenv("QUANT_COMPATIBLE_API_KEY", "")
                url = os.getenv("QUANT_COMPATIBLE_BASE_URL", "")
                model = os.getenv("QUANT_COMPATIBLE_MODEL", "")
                if urlsplit(url).scheme != "https":
                    continue
            elif name == "ollama":
                key, url, model = (
                    "local",
                    "http://127.0.0.1:11434/v1",
                    os.getenv("QUANT_OLLAMA_MODEL", ""),
                )
            else:
                continue
            if not key or not model:
                continue
            try:
                response = ChatClient(
                    api_key=key, base_url=url, model=model, timeout=remaining / (len(order) - index)
                ).complete(messages, **options)
                if response.text.strip() or response.tool_calls:
                    return response
            except (RuntimeError, ValueError, OSError, KeyError, IndexError):
                continue
        raise RuntimeError("没有可用的已配置模型")
