"""社区采集 Provider 契约与工厂（票 67）。

新增平台只需在 `build_providers` 里挂一个实现了 `discover` 的适配器；
Transport 由调用方注入，测试用录制响应体，不触网。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from quant.core.logger import logger
from quant.data.social.base import SOCIAL_PLATFORMS, FetchOutcome
from quant.data.social.transport import Transport

from .taoguba import TaogubaProvider
from .ths import ThsProvider


class SocialProvider(Protocol):
    """票 67 的最小契约；票 68/69 在此之上扩展 `author_meta` / `timeline`。"""

    platform: str
    name: str

    def discover(
        self,
        symbol: str,
        *,
        pages: int = 3,
        since: datetime | None = None,
        until: datetime | None = None,
        known_post_ids: frozenset[str] = frozenset(),
    ) -> FetchOutcome: ...


def build_providers(
    settings: Any,
    *,
    transport: Transport | None = None,
    names: Sequence[str] | None = None,
) -> list[SocialProvider]:
    """按配置装配；未知平台直接跳过（对齐票 62 的 `build_providers` 语义）。"""
    configured = getattr(settings, "social_platforms", None) or []
    wanted = list(names if names is not None else configured)
    providers: list[SocialProvider] = []
    for name in wanted:
        key = str(name).strip().lower()
        if key not in SOCIAL_PLATFORMS:
            logger.warning("未知社区平台：{}", name)
            continue
        if key == "taoguba":
            providers.append(TaogubaProvider(transport=transport))
        elif key == "ths":
            providers.append(
                ThsProvider(
                    api_url=getattr(settings, "social_ths_api_url", None),
                    headless=bool(getattr(settings, "social_ths_headless", True)),
                    qps=float(getattr(settings, "social_ths_qps", 0.2)),
                    wait_selector=getattr(settings, "social_ths_wait_selector", None),
                    channel=getattr(settings, "social_ths_browser_channel", "chrome"),
                    comment_posts=int(getattr(settings, "social_ths_comment_posts", 3)),
                    comment_limit=int(getattr(settings, "social_ths_comment_limit", 10)),
                )
            )
        else:
            logger.warning("未知社区平台实现：{}", key)
    return providers


__all__ = ["SocialProvider", "TaogubaProvider", "ThsProvider", "build_providers"]
