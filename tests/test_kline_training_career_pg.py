from __future__ import annotations

import contextlib
import json
import random
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd
import psycopg
import pytest

from quant.api.repository import Conflict, PgRepository, RepositoryError
from quant.core.config import get_settings
from quant.kline_training import TrainingSession, create_minute_snapshot, create_snapshot

SCHEMA = "kline_training_career_test"
TABLES = (
    "kline_training_session",
    "kline_training_action",
    "kline_training_career_account",
    "kline_training_career_settlement",
)


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - PG 不可用时明确跳过集成测试
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先执行训练生涯账户迁移")
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
            cur.execute(f"CREATE SCHEMA {SCHEMA}")
            for table in TABLES:
                cur.execute(f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)")
            cur.execute(f"SET search_path TO {SCHEMA}")
        yield conn
    finally:
        with contextlib.suppress(Exception), conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
        conn.close()


@pytest.fixture(autouse=True)
def clean(pg: psycopg.Connection) -> Iterator[None]:
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE "
            + ", ".join(f"{SCHEMA}.{table}" for table in TABLES)
            + " RESTART IDENTITY CASCADE"
        )
        cur.execute(
            f"INSERT INTO {SCHEMA}.kline_training_career_account (owner_key) VALUES ('local')"
        )
    yield


@pytest.fixture
def connect() -> Callable[[], psycopg.Connection]:
    def _connect() -> psycopg.Connection:
        return psycopg.connect(
            get_settings().database_url,
            options=f"-c search_path={SCHEMA}",
            connect_timeout=5,
        )

    return _connect


@pytest.fixture
def repo(connect: Callable[[], psycopg.Connection], tmp_path: Path) -> PgRepository:
    return PgRepository(data_dir=tmp_path, connect_fn=connect)


def _session(*, cash: str = "10000", natural_ready: bool = False) -> TrainingSession:
    close = 10 + np.arange(1600) * 0.01
    raw = pd.DataFrame(
        {
            "date": pd.bdate_range("2020-01-01", periods=1600).date,
            "open": close,
            "high": close + 1,
            "low": close - 1,
            "close": close + 0.05,
            "volume": 10000,
            "amount": close * 1000000,
            "tradestatus": 1,
        }
    )
    session = TrainingSession.create(
        create_snapshot(raw, "600000.SH", "测试银行", rng=random.Random(7))
    )
    session.cash = Decimal(cash)
    if natural_ready:
        session.current_index = 148
        session.revision = 148
    return session


def _minute_input(snapshot: dict) -> pd.DataFrame:
    rows = []
    start = max(0, snapshot["training_start"] - 60)
    for daily in snapshot["all_bars"][start : snapshot["training_end"] + 1]:
        day = pd.Timestamp(daily["date"])
        stamps = list(day + pd.to_timedelta([9 * 60 + 35 + 5 * i for i in range(24)], unit="m"))
        stamps += list(day + pd.to_timedelta([13 * 60 + 5 + 5 * i for i in range(24)], unit="m"))
        for index, stamp in enumerate(stamps):
            price = float(daily["open"]) + index * 0.001
            rows.append(
                {
                    "datetime": stamp,
                    "symbol": snapshot["symbol"],
                    "open": price,
                    "high": price + 0.1,
                    "low": price - 0.1,
                    "close": price + 0.0005,
                    "volume": 1000,
                    "amount": price * 1000,
                }
            )
    return pd.DataFrame(rows)


class _FakeMinuteStore:
    def __init__(self, cached: pd.DataFrame | None = None) -> None:
        self.cached = pd.DataFrame() if cached is None else cached
        self.reads: list[tuple[str, object, object]] = []
        self.writes: list[pd.DataFrame] = []
        self.closed = False

    def read(self, symbol: str, start: object, end: object) -> pd.DataFrame:
        self.reads.append((symbol, start, end))
        return self.cached.copy()

    def write(self, frame: pd.DataFrame) -> int:
        self.writes.append(frame.copy())
        return len(frame)

    def close(self) -> None:
        self.closed = True


def _mock_minute_creation(monkeypatch: pytest.MonkeyPatch) -> _FakeMinuteStore:
    store = _FakeMinuteStore()
    monkeypatch.setattr("quant.api.repository.create_minute_store", lambda *_args, **_kwargs: store)
    monkeypatch.setattr(
        "quant.api.repository.BaostockAdapter.fetch_minutes",
        lambda *_args, **_kwargs: pd.DataFrame({"downloaded": [True]}),
    )
    monkeypatch.setattr("quant.api.repository.BaostockAdapter.logout", lambda _self: None)

    def build_snapshot(snapshot: dict, minutes: pd.DataFrame) -> dict:
        if minutes.empty:
            return create_minute_snapshot(snapshot, minutes)
        return create_minute_snapshot(snapshot, _minute_input(snapshot))

    monkeypatch.setattr("quant.api.repository.create_minute_snapshot", build_snapshot)
    return store


def _prepare_create_stock(pg: psycopg.Connection) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "CREATE TABLE IF NOT EXISTS stock (symbol text PRIMARY KEY, name text NOT NULL)"
        )
        cur.execute(
            "INSERT INTO stock VALUES ('600000.SH', '测试银行') ON CONFLICT (symbol) DO NOTHING"
        )


def _insert_session(conn: psycopg.Connection, session: TrainingSession) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO kline_training_session (
              session_id, snapshot, config, current_index, revision, cash, equity_curve,
              created_at, updated_at
            ) VALUES (%s, %s::jsonb, %s::jsonb, %s, %s, %s, %s::jsonb, %s, %s)
            """,
            (
                session.session_id,
                json.dumps(session.snapshot, ensure_ascii=False),
                json.dumps(session.config),
                session.current_index,
                session.revision,
                session.cash,
                json.dumps(session.equity_curve),
                session.created_at,
                session.updated_at,
            ),
        )


def test_early_finish_settles_loss_once_and_preserves_history(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    session = _session(cash="9000")
    _insert_session(pg, session)

    finished = repo.finish_kline_training(session.session_id, 0)
    settlement = finished["career_settlement"]
    assert settlement["balance_before"] == 10000
    assert settlement["settled_balance"] == 9000
    assert settlement["balance_after"] == 9000
    assert settlement["cycle_no"] == 1
    assert repo.get_kline_training_career()["loss_count"] == 1

    restored = repo.get_kline_training(session.session_id)
    assert restored["career_settlement"] == settlement
    history = repo.list_kline_training(status="finished")[0]
    assert history["career_settlement"] == settlement
    first_training_bar = next(bar for bar in finished["bars"] if bar.get("training_index") == 0)
    assert history["start_date"] == first_training_bar["date"]
    assert history["end_date"] == finished["bars"][-1]["date"]

    with pytest.raises(Conflict):
        repo.finish_kline_training(session.session_id, 1)
    assert repo.get_kline_training_career()["balance"] == 9000
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM kline_training_career_settlement")
        assert cur.fetchone()[0] == 1


def test_early_finish_persists_normal_trade_and_forced_sell_on_same_bar(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    session = _session()
    _insert_session(pg, session)
    bought = repo.act_kline_training(session.session_id, "buy", 0)
    finished = repo.finish_kline_training(session.session_id, bought["revision"])

    assert finished["account"]["quantity"] == 0
    assert finished["account"]["cash"] == finished["account"]["total_equity"]
    assert len(finished["actions"]) == 2
    assert finished["actions"][0]["revealed_index"] == finished["actions"][1]["revealed_index"]
    assert finished["actions"][1]["forced"] is True
    assert finished["actions"][1]["price_source"] == "close"
    assert finished["result"]["closed_round_trips"] == 1
    restored = repo.get_kline_training(session.session_id)
    assert restored["actions"] == finished["actions"]
    assert restored["result"]["round_trips"] == finished["result"]["round_trips"]
    with pg.cursor() as cur:
        cur.execute(
            "SELECT count(*), count(*) FILTER (WHERE forced) "
            "FROM kline_training_action WHERE session_id = %s",
            (session.session_id,),
        )
        assert cur.fetchone() == (2, 1)


def test_natural_finish_settles_in_same_action_path(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    session = _session(natural_ready=True)
    _insert_session(pg, session)

    finished = repo.act_kline_training(session.session_id, "hold", 148)

    assert finished["status"] == "finished"
    assert finished["result"]["end_reason"] == "natural"
    assert finished["career_settlement"]["balance_after"] == 10000
    assert finished["visible_count"] == 150


def test_cross_period_action_restores_daily_progress_and_metadata(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    session = _session()
    _insert_session(pg, session)

    bought = repo.act_kline_training(session.session_id, "buy", 0, period="week")
    action = bought["actions"][0]
    assert action["period"] == "week"
    assert action["execution_index"] == action["decision_index"]
    assert action["revealed_index"] > action["execution_index"]
    assert action["price_source"] == "close"
    assert action["price"] == pytest.approx(session.bars[action["decision_index"]]["close"])
    assert len(bought["equity_curve"]) == action["revealed_index"] + 1

    restored = repo.get_kline_training(session.session_id, period="day")
    assert restored["visible_count"] == action["revealed_index"] + 1
    assert len(restored["bars"]) == restored["visible_count"] + 60
    assert restored["actions"] == bought["actions"]
    assert restored["account"] == bought["account"]
    with pg.cursor() as cur:
        cur.execute(
            "SELECT period, execution_index, revealed_index FROM kline_training_action "
            "WHERE session_id = %s",
            (session.session_id,),
        )
        assert cur.fetchone() == ("week", action["execution_index"], action["revealed_index"])


def test_bankruptcy_and_windfall_reset_balance_and_advance_cycle(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE kline_training_career_account SET balance = 500 WHERE owner_key = 'local'"
        )
    bankrupt_session = _session()
    _insert_session(pg, bankrupt_session)
    bankrupt = repo.finish_kline_training(bankrupt_session.session_id, 0)["career_settlement"]
    career = repo.get_kline_training_career()
    assert bankrupt["reset_reason"] == "bankruptcy"
    assert bankrupt["settled_balance"] == 500
    assert bankrupt["balance_after"] == 10000
    assert career["balance"] == 10000
    assert career["cycle_no"] == 2
    assert career["bankruptcy_count"] == 1

    with pg.cursor() as cur:
        cur.execute(
            "UPDATE kline_training_career_account "
            "SET balance = 1000000000 WHERE owner_key = 'local'"
        )
    windfall_session = _session()
    _insert_session(pg, windfall_session)
    windfall = repo.finish_kline_training(windfall_session.session_id, 0)["career_settlement"]
    career = repo.get_kline_training_career()
    assert windfall["reset_reason"] == "windfall"
    assert windfall["cycle_no"] == 2
    assert windfall["balance_after"] == 10000
    assert career["cycle_no"] == 3
    assert career["windfall_count"] == 1


def test_concurrent_finishes_serialize_career_ledger(
    pg: psycopg.Connection, repo: PgRepository
) -> None:
    sessions = [_session(cash="9000"), _session(cash="9000")]
    for session in sessions:
        _insert_session(pg, session)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda item: repo.finish_kline_training(item.session_id, 0), sessions)
        )

    career = repo.get_kline_training_career()
    assert career["balance"] == 8100
    assert career["loss_count"] == 2
    balances = sorted(item["career_settlement"]["balance_before"] for item in results)
    assert balances == [9000, 10000]


def test_concurrent_create_allows_only_one_active_session(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    _prepare_create_stock(pg)
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    _mock_minute_creation(monkeypatch)

    def create() -> dict:
        try:
            return repo.create_kline_training()
        except Conflict as exc:
            return {"error": str(exc)}

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _item: create(), range(2)))

    assert sum("session_id" in result for result in results) == 1
    assert sum("error" in result for result in results) == 1
    assert len(repo.list_kline_training(status="active")) == 1


def test_create_uses_career_balance_and_restores_minute_actions(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    _prepare_create_stock(pg)
    with pg.cursor() as cur:
        cur.execute(
            "UPDATE kline_training_career_account SET balance = 5272.539035881392 "
            "WHERE owner_key = 'local'"
        )
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    _mock_minute_creation(monkeypatch)

    created = repo.create_kline_training(total_bars=60)
    assert created["snapshot_version"] == 5
    assert created["minute_cursor"] is not None
    assert created["account"]["initial_cash"] == pytest.approx(5272.539035881392)
    assert created["account"]["cash"] == pytest.approx(5272.539035881392)

    repo.act_kline_training(created["session_id"], "buy", 0, period="5")
    sold = repo.act_kline_training(created["session_id"], "sell", 1, period="5")
    assert [item["action_seq"] for item in sold["actions"]] == [1, 2]
    assert sold["actions"][0]["decision_index"] == 0
    assert sold["actions"][1]["decision_index"] == 1
    assert all(item["execution_minute_cursor"] is not None for item in sold["actions"])
    restored = repo.get_kline_training(created["session_id"], period="5")
    assert restored["minute_cursor"] == sold["minute_cursor"]
    assert restored["actions"] == sold["actions"]
    assert restored["account"] == sold["account"]


def test_create_uses_valid_minute_cache_without_baostock(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    daily = create_snapshot(raw, "600000.SH", "测试银行", total_bars=60, rng=random.Random(7))
    store = _FakeMinuteStore(_minute_input(daily))
    factory_data_dirs: list[Path] = []
    _prepare_create_stock(pg)
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    monkeypatch.setattr("quant.api.repository.create_snapshot", lambda *_args, **_kwargs: daily)

    def fake_store(_settings: object, *, data_dir: Path) -> _FakeMinuteStore:
        factory_data_dirs.append(data_dir)
        return store

    def unexpected_adapter() -> None:
        pytest.fail("完整分钟缓存命中时不应创建 BaostockAdapter")

    monkeypatch.setattr("quant.api.repository.create_minute_store", fake_store)
    monkeypatch.setattr("quant.api.repository.BaostockAdapter", unexpected_adapter)

    created = repo.create_kline_training(total_bars=60)

    assert created["snapshot_version"] == 5
    assert factory_data_dirs == [repo.data_dir]
    assert len(store.reads) == 1
    assert store.reads[0][0] == "600000.SH"
    assert store.writes == []
    assert store.closed


def test_create_downloads_validates_and_writes_minute_cache(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    daily = create_snapshot(raw, "600000.SH", "测试银行", total_bars=60, rng=random.Random(7))
    minutes = _minute_input(daily)
    store = _FakeMinuteStore()
    fetch_calls: list[tuple[str, object, object]] = []
    logout_calls: list[bool] = []
    _prepare_create_stock(pg)
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    monkeypatch.setattr("quant.api.repository.create_snapshot", lambda *_args, **_kwargs: daily)
    monkeypatch.setattr("quant.api.repository.create_minute_store", lambda *_args, **_kwargs: store)

    def fetch_minutes(_self: object, symbol: str, start: object, end: object) -> pd.DataFrame:
        fetch_calls.append((symbol, start, end))
        return minutes.copy()

    monkeypatch.setattr("quant.api.repository.BaostockAdapter.fetch_minutes", fetch_minutes)
    monkeypatch.setattr(
        "quant.api.repository.BaostockAdapter.logout",
        lambda _self: logout_calls.append(True),
    )

    created = repo.create_kline_training(total_bars=60)

    assert created["snapshot_version"] == 5
    assert fetch_calls == store.reads
    assert len(store.writes) == 1
    pd.testing.assert_frame_equal(store.writes[0], minutes)
    assert logout_calls == [True]
    assert store.closed


def test_create_rejects_invalid_cached_and_downloaded_minutes_without_write(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    daily = create_snapshot(raw, "600000.SH", "测试银行", total_bars=60, rng=random.Random(7))
    incomplete = _minute_input(daily).head(48)
    store = _FakeMinuteStore(incomplete)
    fetch_calls: list[tuple[str, object, object]] = []
    logout_calls: list[bool] = []
    _prepare_create_stock(pg)
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    monkeypatch.setattr("quant.api.repository.create_snapshot", lambda *_args, **_kwargs: daily)
    monkeypatch.setattr("quant.api.repository.create_minute_store", lambda *_args, **_kwargs: store)

    def fetch_minutes(_self: object, symbol: str, start: object, end: object) -> pd.DataFrame:
        fetch_calls.append((symbol, start, end))
        return incomplete.copy()

    monkeypatch.setattr("quant.api.repository.BaostockAdapter.fetch_minutes", fetch_minutes)
    monkeypatch.setattr(
        "quant.api.repository.BaostockAdapter.logout",
        lambda _self: logout_calls.append(True),
    )

    with pytest.raises(RepositoryError, match="每天 48 根"):
        repo.create_kline_training(total_bars=60)

    assert fetch_calls == store.reads
    assert store.writes == []
    assert logout_calls == [True]
    assert store.closed


def test_settlement_failure_rolls_back_session_and_account(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session(cash="9000")
    _insert_session(pg, session)
    original = repo._settle_kline_training_career

    def settle_then_fail(*args, **kwargs):  # type: ignore[no-untyped-def]
        original(*args, **kwargs)
        raise RuntimeError("模拟结算后失败")

    monkeypatch.setattr(repo, "_settle_kline_training_career", settle_then_fail)
    with pytest.raises(RuntimeError, match="模拟结算后失败"):
        repo.finish_kline_training(session.session_id, 0)

    assert repo.get_kline_training(session.session_id)["status"] == "active"
    assert repo.get_kline_training_career()["balance"] == 10000
    with pg.cursor() as cur:
        cur.execute("SELECT count(*) FROM kline_training_career_settlement")
        assert cur.fetchone()[0] == 0


def test_create_prefers_symbol_not_used_in_recent_sessions(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    _prepare_create_stock(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO stock VALUES ('000001.SZ', '平安银行') ON CONFLICT (symbol) DO NOTHING"
        )
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    _mock_minute_creation(monkeypatch)

    previous = _session()
    _insert_session(pg, previous)
    repo.finish_kline_training(previous.session_id, 0)

    created = repo.create_kline_training()

    with pg.cursor() as cur:
        cur.execute(
            "SELECT snapshot->>'symbol' FROM kline_training_session WHERE session_id = %s",
            (created["session_id"],),
        )
        assert cur.fetchone()[0] == "000001.SZ"


def test_create_rejects_when_all_candidates_already_trained(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    _prepare_create_stock(pg)
    with pg.cursor() as cur:
        cur.execute("DELETE FROM stock WHERE symbol <> '600000.SH'")
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    _mock_minute_creation(monkeypatch)

    previous = _session()
    _insert_session(pg, previous)
    repo.finish_kline_training(previous.session_id, 0)

    with pytest.raises(RepositoryError, match="已从候选池移除"):
        repo.create_kline_training()


def test_trained_exclusion_covers_only_most_recent_sessions(
    pg: psycopg.Connection,
    repo: PgRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = pd.DataFrame(_session().snapshot["all_bars"])
    _prepare_create_stock(pg)
    with pg.cursor() as cur:
        cur.execute(
            "INSERT INTO stock VALUES ('000001.SZ', '平安银行') ON CONFLICT (symbol) DO NOTHING"
        )
    monkeypatch.setattr("quant.api.repository.read_daily", lambda *_args: raw.copy())
    monkeypatch.setattr("quant.api.repository.load_events", lambda *_args: [])
    monkeypatch.setattr("quant.api.repository._TRAINED_EXCLUSION_SESSIONS", 1)
    _mock_minute_creation(monkeypatch)

    older = _session()
    _insert_session(pg, older)
    repo.finish_kline_training(older.session_id, 0)
    newer = TrainingSession.create(
        create_snapshot(raw, "000001.SZ", "平安银行", rng=random.Random(7))
    )
    _insert_session(pg, newer)
    repo.finish_kline_training(newer.session_id, 0)

    created = repo.create_kline_training()

    with pg.cursor() as cur:
        cur.execute(
            "SELECT snapshot->>'symbol' FROM kline_training_session WHERE session_id = %s",
            (created["session_id"],),
        )
        assert cur.fetchone()[0] == "600000.SH"
