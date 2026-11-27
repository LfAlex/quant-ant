"""票 41 测试：LLM 解释开关、降级、缓存、提示词约束与 API。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.llm.explainer import DISCLAIMER, EXPLAIN_KINDS, Explainer

SELECTION = {
    "trade_date": "2026-10-30",
    "strategy_name": "多因子综合v1",
    "symbol": "600000.SH",
    "rank": 1,
    "score": 1.25,
    "weight": 0.2,
    "factor_contributions": {"momentum_20": 0.8, "roe_ttm": -0.15},
    "reason_codes": ["动量", "涨停"],
}
BACKTEST = {
    "period": {"start": "2025-10-09", "end": "2026-10-30"},
    "metrics": {
        "total_return": -0.1418,
        "annualized_return": -0.1388,
        "max_drawdown": -0.1564,
        "sharpe_ratio": -0.9,
        "turnover": 6.68,
        "n_trades": 46,
        "fills": 46,
        "total_cost": 3568.0,
    },
}
MARKET = {
    "trade_date": "2026-10-30",
    "breadth": {"up": 3200, "down": 1800, "up_ratio": 0.64},
    "limit_stats": {"limit_up": 42, "limit_break": 8, "max_boards": 5},
    "sentiment": {"thermometer": 62.5, "stage": "发酵", "trend": "升温"},
}


class CountingClient:
    def __init__(self, text: str = "结构化转述文案。") -> None:
        self.text = text
        self.calls: list[str] = []

    def __call__(self, prompt: str) -> str:
        self.calls.append(prompt)
        return self.text


def no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("QUANT_DEEPSEEK_API_KEY", raising=False)


# ---- 开关与降级 ----


def test_disabled_makes_zero_external_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_key(monkeypatch)
    client = CountingClient()
    explainer = Explainer(
        enabled=False, api_key="should-not-be-used", cache_dir=tmp_path, client=client
    )
    result = explainer.explain("selection", SELECTION)

    assert client.calls == []
    assert result.source == "template"
    assert result.reason == "disabled"
    assert result.disclaimer == DISCLAIMER
    assert "600000.SH" in result.text
    assert "多因子综合v1" in result.text
    assert list(tmp_path.glob("*.json")) == []


def test_enabled_without_key_degrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    no_key(monkeypatch)
    client = CountingClient()
    explainer = Explainer(enabled=True, cache_dir=tmp_path, client=client)
    result = explainer.explain("backtest", BACKTEST)

    assert client.calls == []
    assert result.source == "template"
    assert result.reason == "no_api_key"
    assert "-14.18%" in result.text


def test_llm_failure_degrades_without_raising(tmp_path: Path) -> None:
    def boom(_: str) -> str:
        raise RuntimeError("HTTP 429: rate limited")

    explainer = Explainer(enabled=True, api_key="k", cache_dir=tmp_path, client=boom)
    result = explainer.explain("market", MARKET)

    assert result.source == "template"
    assert result.reason == "llm_error:RuntimeError"
    assert "3200" in result.text


def test_empty_llm_response_degrades(tmp_path: Path) -> None:
    explainer = Explainer(
        enabled=True, api_key="k", cache_dir=tmp_path, client=CountingClient("   ")
    )
    result = explainer.explain("selection", SELECTION)
    assert result.source == "template"
    assert result.reason == "empty_response"


def test_unknown_kind_rejected() -> None:
    explainer = Explainer(enabled=False)
    with pytest.raises(ValueError, match="未知解释类型"):
        explainer.explain("forecast", {})


# ---- 成功调用、提示词与缓存 ----


def test_llm_success_and_cache_avoids_repeat_billing(tmp_path: Path) -> None:
    client = CountingClient("该标的综合得分 1.25，权重 20.00%。")
    explainer = Explainer(enabled=True, api_key="k", cache_dir=tmp_path, client=client)

    first = explainer.explain("selection", SELECTION)
    assert first.source == "llm"
    assert first.cached is False
    assert first.text == "该标的综合得分 1.25，权重 20.00%。"
    assert len(client.calls) == 1
    assert len(list(tmp_path.glob("*.json"))) == 1

    second = explainer.explain("selection", SELECTION)
    assert second.source == "llm"
    assert second.cached is True
    assert second.text == first.text
    assert len(client.calls) == 1


def test_prompt_only_restates_input_values(tmp_path: Path) -> None:
    client = CountingClient()
    explainer = Explainer(enabled=True, api_key="k", cache_dir=tmp_path, client=client)
    explainer.explain("selection", SELECTION)

    prompt = client.calls[0]
    assert "禁止推断因果" in prompt
    assert "禁止预测未来涨跌" in prompt
    assert "禁止给出买卖建议" in prompt
    assert "600000.SH" in prompt
    assert "0.8" in prompt
    assert "动量" in prompt
    assert "参考" not in prompt


def test_cache_key_changes_with_payload(tmp_path: Path) -> None:
    client = CountingClient()
    explainer = Explainer(enabled=True, api_key="k", cache_dir=tmp_path, client=client)
    explainer.explain("selection", SELECTION)
    changed = dict(SELECTION, score=2.0)
    explainer.explain("selection", changed)
    assert len(client.calls) == 2
    assert len(list(tmp_path.glob("*.json"))) == 2


# ---- 模板内容 ----


@pytest.mark.parametrize(
    ("kind", "payload", "needles"),
    [
        ("selection", SELECTION, ["600000.SH", "多因子综合v1", "1.25", "20.00%", "动量"]),
        ("backtest", BACKTEST, ["2025-10-09", "-14.18%", "-15.64%", "6.68"]),
        ("market", MARKET, ["3200", "42", "发酵", "升温"]),
    ],
)
def test_template_covers_all_kinds(kind: str, payload: dict[str, Any], needles: list[str]) -> None:
    explainer = Explainer(enabled=False)
    result = explainer.explain(kind, payload)
    assert result.kind == kind
    assert result.source == "template"
    assert result.disclaimer == DISCLAIMER
    for needle in needles:
        assert needle in result.text


# ---- API ----


def _client(explainer: Explainer) -> TestClient:
    return TestClient(
        create_app(object(), static_dir=Path("/nonexistent-dist"), explainer=explainer)
    )


def test_api_explain_disabled_returns_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_key(monkeypatch)
    client = _client(Explainer(enabled=False, cache_dir=tmp_path))
    response = client.post("/api/explain", json={"kind": "market", "payload": MARKET})
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "template"
    assert body["disclaimer"] == DISCLAIMER
    assert body["reason"] == "disabled"


def test_api_explain_success_and_invalid_kind(tmp_path: Path) -> None:
    explainer = Explainer(
        enabled=True,
        api_key="k",
        cache_dir=tmp_path,
        client=CountingClient("模型返回的一句话。"),
    )
    client = _client(explainer)
    ok = client.post("/api/explain", json={"kind": "backtest", "payload": BACKTEST})
    assert ok.status_code == 200
    assert ok.json()["source"] == "llm"
    assert ok.json()["text"] == "模型返回的一句话。"

    bad = client.post("/api/explain", json={"kind": "unknown", "payload": {}})
    assert bad.status_code == 422

    missing = client.post("/api/explain", json={"kind": "market"})
    assert missing.status_code == 200
    assert missing.json()["source"] == "llm"


def test_api_openapi_lists_explain() -> None:
    client = _client(Explainer(enabled=False))
    paths = set(client.get("/openapi.json").json()["paths"])
    assert "/api/explain" in paths
    assert set(EXPLAIN_KINDS) == {"selection", "backtest", "market"}
