from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import NotFound

SESSION_ID = "11111111-1111-1111-1111-111111111111"
DRAWINGS = [
    {
        "name": "fibonacciLine",
        "points": [
            {"timestamp": 1700000000000, "value": 9.8},
            {"timestamp": 1700100000000, "value": 10.6},
        ],
    }
]


class FakeDrawingRepository:
    def __init__(self) -> None:
        self.stock: dict[tuple[str, str, str, str], list[dict]] = {}
        self.training: dict[tuple[str, str, str], list[dict]] = {}

    def health(self) -> dict[str, str]:
        return {"status": "ok", "database": "ok"}

    def get_stock_drawings(self, symbol: str, period: str, adjust: str, owner_key: str = "local"):
        return self.stock.get((owner_key, symbol, period, adjust), [])

    def save_stock_drawings(
        self,
        symbol: str,
        period: str,
        adjust: str,
        drawings: list[dict],
        owner_key: str = "local",
    ):
        self.stock[(owner_key, symbol, period, adjust)] = drawings
        return drawings

    def get_kline_training_drawings(self, session_id: str, period: str, owner_key: str = "local"):
        if session_id != SESSION_ID:
            raise NotFound(f"训练会话 {session_id} 不存在")
        return self.training.get((owner_key, session_id, period), [])

    def save_kline_training_drawings(
        self,
        session_id: str,
        period: str,
        drawings: list[dict],
        owner_key: str = "local",
    ):
        if session_id != SESSION_ID:
            raise NotFound(f"训练会话 {session_id} 不存在")
        self.training[(owner_key, session_id, period)] = drawings
        return drawings


@pytest.fixture
def repo() -> FakeDrawingRepository:
    return FakeDrawingRepository()


@pytest.fixture
def client(repo: FakeDrawingRepository) -> TestClient:
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))


def test_stock_drawings_roundtrip_and_period_isolation(client: TestClient) -> None:
    url = "/api/stocks/600000.SH/drawings"
    assert client.get(url).json() == {"drawings": []}

    saved = client.put(url, json={"drawings": DRAWINGS})
    assert saved.status_code == 200
    assert saved.json()["drawings"][0]["name"] == "fibonacciLine"
    assert client.get(url).json() == saved.json()

    assert client.get(url, params={"period": "week"}).json() == {"drawings": []}
    assert client.get(url, params={"adjust": "hfq"}).json() == {"drawings": []}

    replaced = client.put(url, params={"period": "week"}, json={"drawings": []})
    assert replaced.status_code == 200
    assert client.get(url).json() == saved.json()


def test_training_drawings_are_scoped_to_session_and_validate_session(client: TestClient) -> None:
    url = f"/api/kline-training/sessions/{SESSION_ID}/drawings"
    assert client.get(url).json() == {"drawings": []}

    saved = client.put(url, json={"drawings": DRAWINGS})
    assert saved.status_code == 200
    assert client.get(url).json() == saved.json()
    assert client.get(url, params={"period": "week"}).json() == {"drawings": []}
    # 训练画线不会出现在个股接口
    assert client.get("/api/stocks/600000.SH/drawings").json() == {"drawings": []}

    missing_id = "22222222-2222-2222-2222-222222222222"
    missing = client.get(f"/api/kline-training/sessions/{missing_id}/drawings")
    assert missing.status_code == 404


def test_drawings_payload_is_validated(client: TestClient) -> None:
    bad_point = client.put(
        "/api/stocks/600000.SH/drawings",
        json={"drawings": [{"name": "straightLine", "points": [{"timestamp": "x", "value": 1}]}]},
    )
    assert bad_point.status_code == 422

    empty_points = client.put(
        "/api/stocks/600000.SH/drawings",
        json={"drawings": [{"name": "straightLine", "points": []}]},
    )
    assert empty_points.status_code == 422

    extra = client.put(
        "/api/stocks/600000.SH/drawings",
        json={"drawings": DRAWINGS, "scope": "training"},
    )
    assert extra.status_code == 422
