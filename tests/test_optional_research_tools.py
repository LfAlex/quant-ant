import base64
import io

import pytest

from quant.llm.client import ChatClient, ChatResult
from quant.llm.routing import RoutedChat
from quant.notify.base import NotifyMessage
from quant.notify.channels import DingTalkChannel, WeComChannel
from quant.strategy.config import StrategyConfig
from quant.strategy.templates import templates
from quant.watchlist.preview import preview


def test_templates_validate_and_unavailable_factor_blocks_draft():
    rows = templates()
    assert len(rows) >= 6
    for item in rows:
        if item["missing"]:
            assert item["config"] is None
        else:
            assert StrategyConfig.from_dict(item["config"]).name
    assert all(item["missing"] for item in templates(set()))


def test_provider_route_uses_independent_keys(monkeypatch):
    monkeypatch.setenv("QUANT_LLM_PROVIDERS", "deepseek,ollama")
    monkeypatch.setenv("QUANT_OLLAMA_MODEL", "local-test")
    calls = []

    def complete(self, messages, **kwargs):
        calls.append(self.model)
        if self.model == "deepseek-chat":
            raise RuntimeError("offline")
        assert self.api_key == "local"
        return ChatResult("本地回答", self.model, 0)

    monkeypatch.setattr(ChatClient, "complete", complete)
    assert RoutedChat(api_key="test").chat("任务", "输入").text == "本地回答"
    assert calls == ["deepseek-chat", "local-test"]


def test_image_fallback(monkeypatch):
    sent = []

    def post(url, payload, timeout):
        sent.append(payload["msgtype"])
        return 200, {"errcode": 1 if len(sent) == 1 else 0}

    monkeypatch.setattr("quant.notify.channels.image_payload", lambda text: {"msgtype": "image"})
    result = WeComChannel("test", post=post).send(NotifyMessage("report", "报告", "内容"))
    assert result.ok and sent == ["image", "markdown"]


def test_dingtalk_hosted_image_and_text_retry(monkeypatch, tmp_path):
    sent = []

    def post(url, payload, timeout):
        sent.append(payload)
        return 200, {"errcode": int(payload["msgtype"] == "markdown")}

    monkeypatch.setattr(
        "quant.notify.card.image_payload",
        lambda body: {"image": {"base64": base64.b64encode(b"png").decode()}},
    )
    monkeypatch.setenv("QUANT_NOTIFY_IMAGE_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_NOTIFY_IMAGE_URL", "https://cards.example.test")
    result = DingTalkChannel("test", post=post).send(NotifyMessage("report", "报告", "内容"))
    assert result.ok
    (path,) = tmp_path.glob("*.png")
    assert path.read_bytes() == b"png"
    assert path.name in sent[0]["markdown"]["text"]
    assert sent[1]["msgtype"] == "text"


def workbook(rows):
    package = pytest.importorskip("openpyxl")
    book = package.Workbook()
    for row in rows:
        book.active.append(row)
    output = io.BytesIO()
    book.save(output)
    return base64.b64encode(output.getvalue()).decode()


def test_excel_preview_preserves_codes_and_rejects_ambiguous_tables():
    assert preview("xlsx", workbook([["名称", "证券代码"], ["公司", 1], ["公司", 1]])) == "000001"
    for rows in ([], [["未知", "无效"], [1, 2]]):
        with pytest.raises(ValueError):
            preview("xlsx", workbook(rows))


def test_vision_preview_rejects_non_codes(monkeypatch):
    monkeypatch.setenv("QUANT_OLLAMA_VISION_MODEL", "vision")
    monkeypatch.setattr(
        ChatClient, "complete", lambda *args, **kwargs: ChatResult('{"codes":["bad"]}', "vision", 1)
    )
    with pytest.raises(ValueError):
        preview("png", base64.b64encode(b"\x89PNG\r\n\x1a\n").decode())
