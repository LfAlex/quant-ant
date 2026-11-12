"""票 60：通知平台（多通道路由、失败隔离、签名、去重、脱敏、API）。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.notify import (
    ChannelResult,
    DingTalkChannel,
    EmailChannel,
    FeishuChannel,
    InMemoryNotifyLog,
    NotifyMessage,
    NotifyRouter,
    TelegramChannel,
    WebhookChannel,
    WeComChannel,
)
from quant.notify.channels import dingtalk_signed_url, feishu_signature, redact
from quant.pipeline.daily import (
    DailyPipeline,
    InMemoryRunStore,
    PipelineContext,
    PipelineResult,
    PipelineSettings,
)


class RecordingChannel:
    def __init__(self, name: str, *, fail: bool = False) -> None:
        self.name = name
        self.fail = fail
        self.calls: list[NotifyMessage] = []

    def send(self, message: NotifyMessage) -> ChannelResult:
        self.calls.append(message)
        if self.fail:
            raise RuntimeError("channel down")
        return ChannelResult(self.name, True)


class FakePost:
    def __init__(self, status: int = 200, body: dict | None = None) -> None:
        self.status = status
        self.body = body or {}
        self.calls: list[tuple[str, dict, float]] = []

    def __call__(self, url: str, payload: dict, timeout: float):
        self.calls.append((url, dict(payload), timeout))
        return self.status, self.body


class RaisingPost:
    def __init__(self, message: str) -> None:
        self.message = message

    def __call__(self, url: str, payload: dict, timeout: float):
        raise RuntimeError(self.message)


def _message(kind: str = "report", key: str | None = None) -> NotifyMessage:
    return NotifyMessage(
        kind=kind,
        title="标题",
        text="正文",
        trade_date=date(2026, 11, 11),
        dedupe_key=key,
    )


def test_no_channels_is_noop() -> None:
    router = NotifyRouter([], log=InMemoryNotifyLog())
    report = router.send(_message())
    assert report.results == []
    assert report.skipped == []
    assert report.deduped is False


def test_channel_failure_is_isolated() -> None:
    bad = RecordingChannel("bad", fail=True)
    good = RecordingChannel("good")
    router = NotifyRouter([bad, good], log=InMemoryNotifyLog())
    report = router.send(_message())
    assert [item.channel for item in report.results] == ["bad", "good"]
    assert report.results[0].ok is False
    assert report.results[1].ok is True
    assert len(good.calls) == 1


def test_dedupe_same_message_only_once() -> None:
    channel = RecordingChannel("only")
    log = InMemoryNotifyLog()
    router = NotifyRouter([channel], log=log)
    first = router.send(_message(key="2026-11-11|report"))
    second = router.send(_message(key="2026-11-11|report"))
    assert first.deduped is False
    assert second.deduped is True
    assert len(channel.calls) == 1
    assert log.entries[("report", _message(key="2026-11-11|report").content_key())]


def test_dedupe_can_be_disabled() -> None:
    channel = RecordingChannel("only")
    router = NotifyRouter([channel], log=InMemoryNotifyLog(), dedupe=False)
    router.send(_message(key="same"))
    router.send(_message(key="same"))
    assert len(channel.calls) == 2


def test_routes_and_alert_fallback() -> None:
    a = RecordingChannel("a")
    b = RecordingChannel("b")
    router = NotifyRouter([a, b], routes={"report": ["b"]}, log=InMemoryNotifyLog())
    assert router.resolve("report") == ["b"]
    assert router.resolve("alert") == ["b"]
    assert router.resolve("system_error") == ["b"]
    router.send(_message(kind="alert"))
    assert len(a.calls) == 0 and len(b.calls) == 1


def test_unknown_route_name_is_ignored() -> None:
    a = RecordingChannel("a")
    router = NotifyRouter([a], routes={"report": ["missing"]}, log=InMemoryNotifyLog())
    assert router.resolve("report") == []
    assert router.send(_message()).results == []


def test_dingtalk_signature_vector() -> None:
    expected_sign = "sign=7LVwF0dAF3%2F%2BMRRulbpE4y72Ogzykc6bS2nG4I99T4s%3D"
    expected = dingtalk_signed_url(
        "https://oapi.dingtalk.com/robot/send?access_token=x",
        "SECtestsecret",
        1700000000000,
    )
    assert expected.endswith(f"timestamp=1700000000000&{expected_sign}")
    # 固定在单测里，防止签名实现被无意改动
    assert expected_sign in expected


def test_feishu_signature_vector() -> None:
    expected = "qctwDqaazOo8xxU2d5mAVhFAk6TEeaDHQUh0YMWFIL8="
    assert feishu_signature("SECtestsecret", 1700000000) == expected


def test_dingtalk_payload_and_ok() -> None:
    post = FakePost(body={"errcode": 0, "errmsg": "ok"})
    channel = DingTalkChannel("https://oapi.dingtalk.com/robot/send?access_token=x", post=post)
    result = channel.send(_message())
    assert result.ok is True
    url, payload, timeout = post.calls[0]
    assert payload == {"msgtype": "text", "text": {"content": "标题\n正文"}}
    assert timeout == 5.0


def test_dingtalk_signature_applied_when_secret_present() -> None:
    post = FakePost(body={"errcode": 0})
    channel = DingTalkChannel(
        "https://oapi.dingtalk.com/robot/send?access_token=x",
        secret="SECtestsecret",
        post=post,
        clock=lambda: 1700000000.0,
    )
    channel.send(_message())
    url = post.calls[0][0]
    assert "timestamp=1700000000000" in url
    assert "sign=" in url


def test_wecom_uses_markdown_and_reports_error() -> None:
    post = FakePost(body={"errcode": 93000, "errmsg": "invalid webhook"})
    channel = WeComChannel("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", post=post)
    result = channel.send(_message())
    assert result.ok is False
    assert "invalid webhook" in result.detail
    assert post.calls[0][1]["msgtype"] == "markdown"


def test_feishu_payload_and_signature() -> None:
    post = FakePost(body={"code": 0, "msg": "success"})
    channel = FeishuChannel(
        "https://open.feishu.cn/open-apis/bot/v2/hook/xxx",
        secret="SECtestsecret",
        post=post,
        clock=lambda: 1700000000.0,
    )
    result = channel.send(_message())
    assert result.ok is True
    payload = post.calls[0][1]
    assert payload["timestamp"] == "1700000000"
    assert payload["sign"] == "qctwDqaazOo8xxU2d5mAVhFAk6TEeaDHQUh0YMWFIL8="
    assert payload["content"]["text"] == "标题\n正文"


def test_telegram_redacts_token_on_error() -> None:
    token = "123456:ABC-DEF"
    channel = TelegramChannel(
        token,
        "42",
        post=RaisingPost(f"failed https://api.telegram.org/bot{token}/sendMessage"),
    )
    result = channel.send(_message())
    assert result.ok is False
    assert token not in result.detail
    assert "bot***" in result.detail


def test_telegram_ok() -> None:
    post = FakePost(body={"ok": True})
    channel = TelegramChannel("t", "42", post=post)
    assert channel.send(_message()).ok is True
    assert post.calls[0][1]["chat_id"] == "42"


class FakeSMTP:
    def __init__(self) -> None:
        self.messages = []
        self.logged_in = False

    def __enter__(self) -> FakeSMTP:
        return self

    def __exit__(self, *args) -> None:
        return None

    def starttls(self) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self.logged_in = True

    def send_message(self, message) -> None:
        self.messages.append(message)


def test_email_builds_message() -> None:
    smtp = FakeSMTP()
    channel = EmailChannel(
        "smtp.example.com",
        "from@example.com",
        ["to@example.com"],
        user="from@example.com",
        password="pw",
        smtp_factory=lambda *args: smtp,
    )
    result = channel.send(_message())
    assert result.ok is True
    assert smtp.logged_in is True
    assert len(smtp.messages) == 1
    message = smtp.messages[0]
    assert message["Subject"] == "标题"
    assert message["To"] == "to@example.com"


def test_webhook_http_error() -> None:
    post = FakePost(status=500, body={})
    channel = WebhookChannel("https://example.com/hook", post=post)
    result = channel.send(_message())
    assert result.ok is False
    assert result.detail == "HTTP 500"


def test_redact_masks_query_and_bot_token() -> None:
    text = "https://x/send?access_token=abc&key=def https://api.telegram.org/bot123:XYZ/send"
    masked = redact(text)
    assert "abc" not in masked and "def" not in masked
    assert "123:XYZ" not in masked


class FakeRepository:
    def health(self) -> dict:
        return {"status": "ok", "database": "ok", "data_dir": "data"}


def test_api_channels_are_redacted_and_test_endpoint_works() -> None:
    channel = WebhookChannel(
        "https://hooks.example.com/path/very-secret?token=abc", post=FakePost(status=200)
    )
    router = NotifyRouter([channel], log=InMemoryNotifyLog())
    app = create_app(
        FakeRepository(),
        static_dir=Path("/nonexistent-dist"),
        notify_router=router,
    )
    client = TestClient(app)

    response = client.get("/api/notify/channels")
    assert response.status_code == 200
    body = response.json()
    assert body["channels"] == [{"name": "webhook", "target": "hooks.example.com"}]
    assert "very-secret" not in response.text and "abc" not in response.text
    assert body["routes"]["report"] == ["webhook"]

    ok = client.post("/api/notify/test", json={"channel": "webhook"})
    assert ok.status_code == 200
    assert ok.json()["ok"] is True

    missing = client.post("/api/notify/test", json={"channel": "dingtalk"})
    assert missing.status_code == 404


class FailingIngestBackend:
    def ingest(self, ctx):
        raise RuntimeError("boom")

    def __getattr__(self, name):
        return lambda ctx: {}


def test_pipeline_alert_goes_through_router() -> None:
    channel = RecordingChannel("alert")
    router = NotifyRouter([channel], log=InMemoryNotifyLog())
    pipeline = DailyPipeline(
        FailingIngestBackend(),
        PipelineSettings(max_retries=1),
        run_store=InMemoryRunStore(),
        notify_router=router,
    )
    result = pipeline.run(date(2026, 11, 11))
    assert result.status == "failed"
    assert len(channel.calls) == 1
    assert channel.calls[0].kind == "alert"
    assert "日终链路" in channel.calls[0].title


def test_pipeline_success_report_respects_notify_on_success() -> None:
    channel = RecordingChannel("report")
    router = NotifyRouter([channel], log=InMemoryNotifyLog())
    pipeline = DailyPipeline(
        FailingIngestBackend(),
        PipelineSettings(notify_on_success=True),
        run_store=InMemoryRunStore(),
        notify_router=router,
    )
    result = PipelineResult(
        run_id=1,
        trade_date=date(2026, 11, 11),
        data_snapshot_date=date(2026, 11, 11),
        mode="manual",
        status="done",
        steps=[],
        signal_counts={1: 3},
        strategy_names={1: "demo"},
    )
    ctx = PipelineContext(result.trade_date, result.data_snapshot_date)
    pipeline._notify_success(result, ctx)
    assert len(channel.calls) == 1
    assert channel.calls[0].kind == "report"

    # decision 步已经推送过仪表盘时，不再补发通用成功报告
    ctx.details["report_sent"] = True
    pipeline._notify_success(result, ctx)
    assert len(channel.calls) == 1
