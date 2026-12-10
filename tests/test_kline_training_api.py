from __future__ import annotations

import json
import random
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant.api.app import create_app
from quant.api.repository import Conflict, NotFound, RepositoryError
from quant.kline_career import (
    CAREER_BANKRUPTCY_THRESHOLD,
    CAREER_INITIAL_BALANCE,
    CAREER_WINDFALL_THRESHOLD,
    settle_career,
)
from quant.kline_training import TrainingConflict, TrainingError, TrainingSession, create_snapshot


def _session(period: str = "day", total_bars: int = 150) -> TrainingSession:
    rows = 1600
    close = 10 + np.arange(rows) * 0.01
    raw = pd.DataFrame(
        {
            "date": pd.bdate_range("2020-01-01", periods=rows).date,
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close + 0.05,
            "volume": 10000,
            "amount": close * 1000000,
            "tradestatus": 1,
        }
    )
    return TrainingSession.create(
        create_snapshot(
            raw,
            "600000.SH",
            "测试银行",
            period=period,
            total_bars=total_bars,
            rng=random.Random(7),
        )  # type: ignore[arg-type]
    )


class FakeTrainingRepository:
    def __init__(self) -> None:
        self.sessions: dict[str, TrainingSession] = {}
        self.settlements: dict[str, dict] = {}
        self.balance = CAREER_INITIAL_BALANCE
        self.cycle_no = 1
        self.loss_count = 0
        self.bankruptcy_count = 0
        self.windfall_count = 0
        self.career_updated_at = datetime.now(UTC).isoformat()

    def health(self) -> dict[str, str]:
        return {"status": "ok", "database": "ok"}

    def get_kline_training_career(self, owner_key: str = "local") -> dict:
        return {
            "balance": float(self.balance),
            "cycle_no": self.cycle_no,
            "loss_count": self.loss_count,
            "bankruptcy_count": self.bankruptcy_count,
            "windfall_count": self.windfall_count,
            "initial_balance": float(CAREER_INITIAL_BALANCE),
            "bankruptcy_threshold": float(CAREER_BANKRUPTCY_THRESHOLD),
            "windfall_threshold": float(CAREER_WINDFALL_THRESHOLD),
            "updated_at": self.career_updated_at,
        }

    def _with_settlement(self, payload: dict) -> dict:
        settlement = self.settlements.get(payload["session_id"])
        if payload["status"] == "finished" and settlement is not None:
            payload["career_settlement"] = dict(settlement)
        return payload

    def _settle(self, session: TrainingSession) -> None:
        if session.session_id in self.settlements:
            return
        assert session.result is not None
        settlement = settle_career(self.balance, session.result["training_return_pct"])
        self.balance = settlement.balance_after
        self.cycle_no += int(settlement.reset_reason is not None)
        self.loss_count += int(settlement.is_loss)
        self.bankruptcy_count += int(settlement.reset_reason == "bankruptcy")
        self.windfall_count += int(settlement.reset_reason == "windfall")
        self.career_updated_at = session.finished_at.isoformat()
        self.settlements[session.session_id] = {
            "settlement_id": len(self.settlements) + 1,
            "session_id": session.session_id,
            "cycle_no": self.cycle_no - int(settlement.reset_reason is not None),
            "training_return_pct": float(settlement.training_return_pct),
            "balance_before": float(settlement.balance_before),
            "settled_balance": float(settlement.settled_balance),
            "balance_after": float(settlement.balance_after),
            "reset_reason": settlement.reset_reason,
            "settled_at": self.career_updated_at,
        }

    def create_kline_training(
        self,
        period: str = "day",
        total_bars: int = 150,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict:
        if any(item.status == "active" for item in self.sessions.values()):
            raise Conflict("存在未完成训练，请先继续并结算，再开始新训练")
        session = _session(period, total_bars)
        self.sessions[session.session_id] = session
        return session.to_response(period=period, ma_windows=ma_windows)  # type: ignore[arg-type]

    def list_kline_training(
        self,
        status: Literal["active", "finished"] | None = None,
        limit: int = 50,
        owner_key: str = "local",
    ) -> list[dict]:
        return [
            self._with_settlement(session.summary())
            for session in self.sessions.values()
            if status is None or session.status == status
        ][:limit]

    def _get(self, session_id: str) -> TrainingSession:
        try:
            return self.sessions[session_id]
        except KeyError as exc:
            raise NotFound("训练会话不存在") from exc

    def get_kline_training(
        self,
        session_id: str,
        period: str | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict:
        return self._with_settlement(
            self._get(session_id).to_response(  # type: ignore[arg-type]
                period=period, ma_windows=ma_windows
            )
        )

    def get_kline_training_bars(
        self,
        session_id: str,
        cursor: int,
        direction: str,
        limit: int,
        period: str | None = None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict:
        return self._get(session_id).bar_page(  # type: ignore[arg-type]
            cursor, direction, limit, period=period, ma_windows=ma_windows
        )

    def get_kline_training_chips(
        self,
        session_id: str,
        period: str,
        cursor: int,
        window: int = 120,
        owner_key: str = "local",
    ) -> dict:
        try:
            return self._get(session_id).chip_distribution(  # type: ignore[arg-type]
                period, cursor, window
            )
        except TrainingError as exc:
            raise RepositoryError(str(exc)) from exc

    def act_kline_training(
        self,
        session_id: str,
        action: str,
        expected_revision: int,
        period: str | None = None,
        position: str = "full",
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict:
        session = self._get(session_id)
        try:
            session.apply_action(  # type: ignore[arg-type]
                action, expected_revision, period=period, position=position
            )
        except TrainingConflict as exc:
            raise Conflict(str(exc)) from exc
        if session.status == "finished":
            self._settle(session)
        return self._with_settlement(
            session.to_response(period=period, ma_windows=ma_windows)  # type: ignore[arg-type]
        )

    def finish_kline_training(
        self,
        session_id: str,
        expected_revision: int,
        period=None,
        ma_windows: tuple[int, ...] | None = None,
        owner_key: str = "local",
    ) -> dict:
        session = self._get(session_id)
        try:
            session.finish(expected_revision)
        except TrainingConflict as exc:
            raise Conflict(str(exc)) from exc
        self._settle(session)
        return self._with_settlement(session.to_response(ma_windows=ma_windows))


@pytest.fixture()
def repo() -> FakeTrainingRepository:
    return FakeTrainingRepository()


@pytest.fixture()
def client(repo: FakeTrainingRepository) -> TestClient:
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))


def _create(client: TestClient) -> dict:
    response = client.post("/api/kline-training/sessions")
    assert response.status_code == 201
    return response.json()


def test_create_get_and_list_are_blind(client: TestClient) -> None:
    created = _create(client)
    assert created["visible_count"] == 1
    assert created["total_bars"] == 150
    assert created["initial_visible_bars"] == 1
    assert len(created["bars"]) == 61
    assert created["account"]["training_return_pct"] == 0
    assert created["account"]["initial_cash"] == 10000
    assert created["account"]["position_pct"] == 0
    assert "identity" not in created
    assert "date" not in created["bars"][0]
    encoded = json.dumps(created, ensure_ascii=False)
    assert "600000.SH" not in encoded
    assert "测试银行" not in encoded
    assert "2020-" not in encoded

    session_id = created["session_id"]
    restored = client.get(f"/api/kline-training/sessions/{session_id}")
    assert restored.status_code == 200
    assert restored.json() == created
    history = client.get("/api/kline-training/sessions?status=active&limit=10")
    assert history.status_code == 200
    assert len(history.json()) == 1
    assert "identity" not in history.json()[0]
    assert "bars" not in history.json()[0]


def test_chip_distribution_is_blind_and_limited_to_revealed_cursors(
    client: TestClient,
) -> None:
    created = _create(client)
    session_id = created["session_id"]
    for period in ("day", "week", "month"):
        detail = client.get(
            f"/api/kline-training/sessions/{session_id}", params={"period": period}
        ).json()
        latest = detail["bars"][-1]
        response = client.get(
            f"/api/kline-training/sessions/{session_id}/chip-distribution",
            params={"period": period, "cursor": latest["cursor"], "window": 60},
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["cursor"] == latest["cursor"]
        assert payload["revision"] == 0
        assert payload["latest_close"] == pytest.approx(latest["close"])
        assert payload["adjust"] == "raw" and payload["estimated"] is True
        assert sum(point["weight_pct"] for point in payload["points"]) == pytest.approx(100)
        encoded = json.dumps(payload, ensure_ascii=False)
        assert "600000.SH" not in encoded and "2020-" not in encoded
        assert "as_of" not in payload and "symbol" not in payload

        historical = detail["bars"][0]
        historical_response = client.get(
            f"/api/kline-training/sessions/{session_id}/chip-distribution",
            params={"period": period, "cursor": historical["cursor"]},
        )
        assert historical_response.status_code == 200
        assert historical_response.json()["latest_close"] == pytest.approx(historical["close"])
        future = client.get(
            f"/api/kline-training/sessions/{session_id}/chip-distribution",
            params={"period": period, "cursor": latest["cursor"] + 10000},
        )
        assert future.status_code == 400

    assert (
        client.get(
            f"/api/kline-training/sessions/{session_id}/chip-distribution",
            params={"period": "day", "cursor": created["bars"][-1]["cursor"], "window": 20},
        ).status_code
        == 422
    )
    advanced = client.post(
        f"/api/kline-training/sessions/{session_id}/actions",
        json={"action": "hold", "expected_revision": 0, "period": "day"},
    ).json()
    latest = advanced["bars"][-1]
    refreshed = client.get(
        f"/api/kline-training/sessions/{session_id}/chip-distribution",
        params={"period": "day", "cursor": latest["cursor"]},
    )
    assert refreshed.status_code == 200
    assert refreshed.json()["revision"] == 1
    assert refreshed.json()["latest_close"] == pytest.approx(latest["close"])


def test_active_training_is_restorable_and_blocks_create_until_settled(
    client: TestClient,
) -> None:
    created = _create(client)
    career_before = client.get("/api/kline-training/career").json()

    blocked = client.post("/api/kline-training/sessions", json={"total_bars": 60})
    assert blocked.status_code == 409
    restored = client.get(f"/api/kline-training/sessions/{created['session_id']}")
    assert restored.status_code == 200
    assert restored.json() == created
    assert client.get("/api/kline-training/career").json() == career_before

    finished = client.post(
        f"/api/kline-training/sessions/{created['session_id']}/finish",
        json={"expected_revision": 0},
    )
    assert finished.status_code == 200
    assert finished.json()["career_settlement"]["balance_before"] == 10000
    assert client.post("/api/kline-training/sessions").status_code == 201


def test_actions_revision_conflict_and_refresh_recovery(client: TestClient) -> None:
    created = _create(client)
    session_id = created["session_id"]
    url = f"/api/kline-training/sessions/{session_id}/actions"

    rejected = client.post(url, json={"action": "sell", "expected_revision": 0})
    assert rejected.status_code == 409
    assert client.get(f"/api/kline-training/sessions/{session_id}").json()["revision"] == 0

    stale = client.post(url, json={"action": "hold", "expected_revision": 9})
    assert stale.status_code == 409

    bought = client.post(url, json={"action": "buy", "expected_revision": 0})
    assert bought.status_code == 200
    assert bought.json()["visible_count"] == 2
    assert bought.json()["account"]["quantity"] > 0
    repeated = client.post(url, json={"action": "buy", "expected_revision": 0})
    assert repeated.status_code == 409

    sold = client.post(url, json={"action": "sell", "expected_revision": 1})
    assert sold.status_code == 200
    assert sold.json()["visible_count"] == 3
    restored = client.get(f"/api/kline-training/sessions/{session_id}").json()
    assert restored == sold.json()
    assert len(restored["actions"]) == 2


def test_fractional_position_actions_flow_through_api(client: TestClient) -> None:
    created = _create(client)
    url = f"/api/kline-training/sessions/{created['session_id']}/actions"
    bought = client.post(url, json={"action": "buy", "expected_revision": 0, "position": "half"})
    assert bought.status_code == 200
    original_quantity = bought.json()["account"]["quantity"]
    sold = client.post(url, json={"action": "sell", "expected_revision": 1, "position": "half"})
    assert sold.status_code == 200
    assert sold.json()["actions"][-1]["quantity"] == original_quantity // 2 // 100 * 100
    assert sold.json()["account"]["quantity"] == (
        original_quantity - original_quantity // 2 // 100 * 100
    )
    invalid = client.post(
        url, json={"action": "sell", "expected_revision": 2, "position": "thirds"}
    )
    assert invalid.status_code == 422


def test_finish_reveals_only_displayed_bars_and_rejects_later_actions(client: TestClient) -> None:
    created = _create(client)
    session_id = created["session_id"]
    client.post(
        f"/api/kline-training/sessions/{session_id}/actions",
        json={"action": "hold", "expected_revision": 0},
    )
    finished = client.post(
        f"/api/kline-training/sessions/{session_id}/finish",
        json={"expected_revision": 1},
    )
    assert finished.status_code == 200
    payload = finished.json()
    assert payload["status"] == "finished"
    assert payload["identity"]["symbol"] == "600000.SH"
    assert len(payload["bars"]) == 62
    assert all("date" in bar for bar in payload["bars"])
    assert payload["result"]["end_reason"] == "early"

    later = client.post(
        f"/api/kline-training/sessions/{session_id}/actions",
        json={"action": "hold", "expected_revision": 2},
    )
    assert later.status_code == 409
    history = client.get("/api/kline-training/sessions?status=finished").json()
    assert history[0]["identity"]["name"] == "测试银行"


def test_career_settlement_and_simulation_history(
    client: TestClient, repo: FakeTrainingRepository
) -> None:
    initial = client.get("/api/kline-training/career")
    assert initial.status_code == 200
    assert initial.json()["balance"] == 10000
    assert initial.json()["loss_count"] == 0

    created = _create(client)
    assert "career_settlement" not in created
    repo.sessions[created["session_id"]].cash = Decimal("9000")
    finished = client.post(
        f"/api/kline-training/sessions/{created['session_id']}/finish",
        json={"expected_revision": 0},
    )
    assert finished.status_code == 200
    settlement = finished.json()["career_settlement"]
    assert settlement["balance_before"] == 10000
    assert settlement["settled_balance"] == 9000
    assert settlement["balance_after"] == 9000
    assert settlement.get("reset_reason") is None

    career = client.get("/api/kline-training/career").json()
    assert career["balance"] == 9000
    assert career["loss_count"] == 1
    restored = client.get(f"/api/kline-training/sessions/{created['session_id']}").json()
    assert restored["career_settlement"] == settlement
    history = client.get("/api/kline-training/sessions?status=finished").json()[0]
    assert history["career_settlement"] == settlement
    first_training_bar = next(bar for bar in restored["bars"] if bar.get("training_index") == 0)
    assert history["start_date"] == first_training_bar["date"]
    assert history["end_date"] == restored["bars"][-1]["date"]


def test_training_request_validation_and_not_found(client: TestClient) -> None:
    created = _create(client)
    session_id = created["session_id"]
    invalid = client.post(
        f"/api/kline-training/sessions/{session_id}/actions",
        json={"action": "hold", "expected_revision": -1},
    )
    assert invalid.status_code == 422
    assert client.get("/api/kline-training/sessions/not-a-uuid").status_code == 422
    missing = client.get("/api/kline-training/sessions/00000000-0000-0000-0000-000000000000")
    assert missing.status_code == 404


@pytest.mark.parametrize("period", ["day", "week", "month"])
def test_create_period_only_selects_initial_switchable_view(
    client: TestClient, period: str
) -> None:
    response = client.post("/api/kline-training/sessions", json={"period": period})
    assert response.status_code == 201
    assert response.json()["period"] == period
    assert response.json()["period_mode"] == "switchable"
    assert response.json()["config"]["period"] == period
    invalid = client.post("/api/kline-training/sessions", json={"period": "minute"})
    assert invalid.status_code == 422


@pytest.mark.parametrize("total_bars", [60, 90, 150])
def test_create_accepts_selectable_training_days(client: TestClient, total_bars: int) -> None:
    response = client.post("/api/kline-training/sessions", json={"total_bars": total_bars})
    assert response.status_code == 201
    assert response.json()["total_bars"] == total_bars
    assert response.json()["visible_count"] == 1
    assert response.json()["config"]["total_bars"] == total_bars
    invalid = client.post("/api/kline-training/sessions", json={"total_bars": 30})
    assert invalid.status_code == 422


def test_period_switch_and_cross_period_action_use_shared_daily_progress(
    client: TestClient,
) -> None:
    created = _create(client)
    session_id = created["session_id"]
    weekly = client.get(f"/api/kline-training/sessions/{session_id}", params={"period": "week"})
    assert weekly.status_code == 200
    assert weekly.json()["period"] == "week"
    assert weekly.json()["revision"] == created["revision"]
    assert weekly.json()["current_index"] == created["current_index"]
    assert weekly.json()["account"] == created["account"]
    assert all("date" not in bar for bar in weekly.json()["bars"])

    response = client.post(
        f"/api/kline-training/sessions/{session_id}/actions",
        json={"action": "buy", "expected_revision": 0, "period": "week"},
    )
    assert response.status_code == 200
    bought = response.json()
    action = bought["actions"][0]
    assert action["period"] == "week"
    assert action["execution_index"] == action["decision_index"]
    assert action["revealed_index"] > action["execution_index"]
    assert action["price_source"] == "close"
    assert action["price"] == pytest.approx(created["bars"][-1]["close"])
    assert bought["visible_count"] == action["revealed_index"] + 1
    daily = client.get(
        f"/api/kline-training/sessions/{session_id}", params={"period": "day"}
    ).json()
    assert len(daily["bars"]) == bought["visible_count"] + 60
    assert daily["account"] == bought["account"]

    page = client.get(
        f"/api/kline-training/sessions/{session_id}/bars",
        params={
            "cursor": weekly.json()["bars"][0]["cursor"],
            "direction": "before",
            "limit": 5,
            "period": "week",
        },
    )
    assert page.status_code == 200
    assert len(page.json()["bars"]) == 5
    assert all("date" not in bar for bar in page.json()["bars"])
    invalid = client.get(f"/api/kline-training/sessions/{session_id}", params={"period": "minute"})
    assert invalid.status_code == 422


def test_bar_pagination_is_blind_until_finish(client: TestClient) -> None:
    created = _create(client)
    session_id = created["session_id"]
    first_cursor = created["bars"][0]["cursor"]
    page = client.get(
        f"/api/kline-training/sessions/{session_id}/bars",
        params={"cursor": first_cursor, "direction": "before", "limit": 20},
    )
    assert page.status_code == 200
    assert len(page.json()["bars"]) == 20
    encoded = json.dumps(page.json(), ensure_ascii=False)
    assert "date" not in encoded
    assert "600000.SH" not in encoded
    future = client.get(
        f"/api/kline-training/sessions/{session_id}/bars",
        params={"cursor": created["bars"][-1]["cursor"], "direction": "after"},
    )
    assert future.json() == {"bars": [], "has_more_before": False, "has_more_after": False}

    client.post(f"/api/kline-training/sessions/{session_id}/finish", json={"expected_revision": 0})
    revealed = client.get(
        f"/api/kline-training/sessions/{session_id}/bars",
        params={"cursor": created["bars"][-1]["cursor"], "direction": "after", "limit": 200},
    )
    assert revealed.status_code == 200
    assert revealed.json()["bars"][0]["training_index"] == 1
    assert "date" in revealed.json()["bars"][0]


def test_ma_query_param_controls_visible_ma_windows(client: TestClient) -> None:
    created = client.post("/api/kline-training/sessions", params={"ma": "3,7"})
    assert created.status_code == 201
    payload = created.json()
    assert set(payload["bars"][-1]["ma"]) == {"3", "7"}

    session_id = payload["session_id"]
    fetched = client.get(f"/api/kline-training/sessions/{session_id}", params={"ma": "3,7"})
    assert fetched.status_code == 200
    assert set(fetched.json()["bars"][-1]["ma"]) == {"3", "7"}

    default = client.get(f"/api/kline-training/sessions/{session_id}")
    assert set(default.json()["bars"][-1]["ma"]) == {"5", "10", "20", "60"}

    for invalid in ("0", "1,2,3,4,5,6,7", "abc"):
        response = client.get(f"/api/kline-training/sessions/{session_id}", params={"ma": invalid})
        assert response.status_code == 422
