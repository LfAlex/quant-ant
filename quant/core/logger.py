"""全局日志：loguru 单点初始化。"""

import sys

from loguru import logger

_CONFIGURED = False


def setup_logger(level: str = "INFO") -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    logger.remove()
    logger.add(
        sys.stderr,
        level=level.upper(),
        format=(
            "<green>{time:HH:mm:ss}</green> | "
            "<level>{level: <7}</level> | "
            "{name}:{line} - {message}"
        ),
    )
    _CONFIGURED = True


__all__ = ["logger", "setup_logger"]
