"""告警出口兼容层：钉钉 webhook（可选）+ 测试用记录器。

实际通道实现在 `quant.notify`（票 60）；这里保留原名字与签名，避免动票 23/24/33/54
的测试与现有脚本。
"""

from __future__ import annotations

from quant.notify.base import NotifyMessage
from quant.notify.channels import DingTalkChannel


class DingTalkNotifier:
    """向钉钉机器人 webhook 发送文本消息。"""

    def __init__(self, timeout: float = 5.0) -> None:
        self.timeout = timeout

    def send(self, webhook: str, text: str) -> bool:
        message = NotifyMessage(kind="alert", title="", text=text)
        return DingTalkChannel(webhook, timeout=self.timeout).send(message).ok


class RecordingNotifier:
    """测试用：记录所有发送内容。"""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []
        self.fail = False

    def send(self, webhook: str, text: str) -> bool:
        if self.fail:
            raise RuntimeError("notifier down")
        self.messages.append((webhook, text))
        return True
