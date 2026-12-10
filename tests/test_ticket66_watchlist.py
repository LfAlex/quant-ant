"""票 66 回归：自选股导入解析、幂等存储、聚合卡片（PIT）、API。

延续票 59 验收 9：打真实 PG（独立 schema，表结构 `LIKE public.* INCLUDING ALL`）+ 真实 parquet，
不伪造 jsonb/返回形状。PG 或目标表不可用时整文件 skip。
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from quant.api.app import create_app
from quant.api.repository import NotFound, PgRepository
from quant.core.config import get_settings
from quant.data.news.base import SHANGHAI
from quant.watchlist import (
    build_watchlist,
    latest_open_date,
    resolve_import,
    resolve_symbol,
    tokenize_import,
)
from quant.watchlist.importer import all_tables
from quant.watchlist.store import (
    add_item,
    add_many,
    create_group,
    delete_group,
    get_item,
    list_items,
    membership,
    remove_item,
)

SCHEMA = "ticket66_test"
TABLES = (
    "stock",
    "trade_calendar",
    "strategy_config",
    "strategy_signal",
    "decision_report",
    "news_item",
    "llm_analysis",
    "watchlist_group",
    "watchlist_item",
)
T = date(2026, 11, 11)
T1 = date(2026, 11, 10)
FUTURE = date(2026, 11, 13)

PUFA = "600000.SH"
PINGAN = "000001.SZ"
MAOTAI = "600519.SH"
DUP_A = "600001.SH"
DUP_B = "000003.SZ"

STOCKS = (
    (PUFA, "浦发银行", "SH", "主板"),
    (PINGAN, "平安银行", "SZ", "主板"),
    (MAOTAI, "贵州茅台", "SH", "主板"),
    (DUP_A, "重复名称", "SH", "主板"),
    (DUP_B, "重复名称", "SZ", "主板"),
)
ALIASES = {
    MAOTAI: ("茅台",),
    PUFA: ("同名别名",),
    PINGAN: ("同名别名",),
}


@pytest.fixture(scope="module")
def pg() -> Iterator[psycopg.Connection]:
    try:
        conn = psycopg.connect(get_settings().database_url, autocommit=True, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001 - 没有 PG 不算通过也不算失败
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    try:
        with conn.cursor() as cur:
            for table in TABLES:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    pytest.skip(f"public.{table} 不存在，先跑 scripts/bootstrap_db.sql")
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
def clean(request: pytest.FixtureRequest) -> Iterator[None]:
    if "pg" not in request.fixturenames:
        yield
        return
    conn: psycopg.Connection = request.getfixturevalue("pg")
    with conn.cursor() as cur:
        cur.execute(f"TRUNCATE {', '.join(TABLES)}")
    yield


@pytest.fixture
def connect() -> Callable[[], psycopg.Connection]:
    def _connect() -> psycopg.Connection:
        return psycopg.connect(
            get_settings().database_url,
            autocommit=True,
            options=f"-c search_path={SCHEMA}",
            connect_timeout=5,
        )

    return _connect


def _write_daily(root: Path, symbol: str, rows: list[dict[str, Any]]) -> None:
    year_dir = root / "daily" / f"year={rows[0]['date'].year}"
    year_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(year_dir / f"symbol={symbol}.parquet", index=False)


def _bar(day: date, close: float) -> dict[str, Any]:
    return {"date": day, "open": close, "high": close, "low": close, "close": close}


def _seed(conn: psycopg.Connection, root: Path) -> None:
    with conn.cursor() as cur:
        for symbol, name, exchange, board in STOCKS:
            cur.execute(
                "INSERT INTO stock (symbol, name, exchange, board, list_date) "
                "VALUES (%s, %s, %s, %s, %s)",
                (symbol, name, exchange, board, date(2000, 1, 1)),
            )
        calendar = ((date(2026, 11, 9), True), (T1, True), (T, True), (date(2026, 11, 12), False))
        for day, is_open in calendar:
            cur.execute(
                "INSERT INTO trade_calendar (cal_date, is_open) VALUES (%s, %s)",
                (day, is_open),
            )
        cur.execute(
            "INSERT INTO strategy_config (strategy_id, name, version, config, lineage, status) "
            "VALUES (1, '默认策略', 1, %s, %s, 'active')",
            (Jsonb({}), Jsonb({})),
        )
        # 最新信号 T；更早 T-1 分更高（验证取最近而非最高）；FUTURE 不得可见
        for symbol, day, score in (
            (PUFA, T, 0.9),
            (PINGAN, T, 0.5),
            (MAOTAI, T, 0.95),
            (PUFA, T1, 0.99),
            (PUFA, FUTURE, 1.0),
        ):
            cur.execute(
                "INSERT INTO strategy_signal (strategy_id, trade_date, symbol, score) "
                "VALUES (1, %s, %s, %s)",
                (day, symbol, score),
            )
        card = {
            "symbol": PUFA,
            "conclusion": "关注",
            "trend": "上升",
            "close": 11.0,
            # 与真实 decision_report 同形：数值价位之外还带字符串 basis
            "levels": {
                "entry": None,
                "stop": 9.5,
                "target": 13.0,
                "basis": "entry=signal.entry_price@2026-10-30；stop=min(20日低点, entry×0.95)",
            },
            "strategy_name": "默认策略",
            "rank": 2,
        }
        reports = (
            (T, [card, {**card, "symbol": PINGAN, "conclusion": "观察"}], "h1"),
            (T1, [{**card, "conclusion": "老结论"}], "h0"),
            (FUTURE, [{**card, "conclusion": "未来结论"}], "h2"),
        )
        with conn.cursor() as cur:
            for day, cards, digest in reports:
                cur.execute(
                    "INSERT INTO decision_report (trade_date, payload, content_hash) "
                    "VALUES (%s, %s, %s)",
                    (day, Jsonb({"cards": cards}), digest),
                )
        news = (
            (PUFA, "旧闻", datetime(2026, 11, 1, 9, 0, tzinfo=SHANGHAI), "n0"),
            (PUFA, "T-1 新闻", datetime(2026, 11, 10, 9, 0, tzinfo=SHANGHAI), "n1"),
            (PUFA, "T 新闻", datetime(2026, 11, 11, 10, 0, tzinfo=SHANGHAI), "n2"),
            (PUFA, "未来新闻", datetime(2026, 11, 13, 10, 0, tzinfo=SHANGHAI), "n3"),
            (PINGAN, "平安新闻", datetime(2026, 11, 10, 8, 0, tzinfo=SHANGHAI), "n4"),
        )
        with conn.cursor() as cur:
            for symbol, title, published, digest in news:
                cur.execute(
                    "INSERT INTO news_item "
                    "(symbol, kind, provider, title, published_at, dedupe_hash) "
                    "VALUES (%s, 'news', 'searxng', %s, %s, %s)",
                    (symbol, title, published, digest),
                )
        llm = (
            (PUFA, T, "ok", {"conclusion": "看多"}),
            (PUFA, T1, "ok", {"conclusion": "看空"}),
            (PUFA, FUTURE, "ok", {"conclusion": "未来看多"}),
            (PINGAN, T, "disabled", {"conclusion": "不应展示"}),
        )
        with conn.cursor() as cur:
            for symbol, day, status, conclusion in llm:
                cur.execute(
                    "INSERT INTO llm_analysis "
                    "(trade_date, symbol, model, prompt_hash, evidence_hash, status, conclusion) "
                    "VALUES (%s, %s, 'deepseek-chat', 'p', %s, %s, %s)",
                    (day, symbol, f"{symbol}-{day}", status, Jsonb(conclusion)),
                )

    lines = [f"{symbol},{alias}" for symbol, values in ALIASES.items() for alias in values]
    (root / "symbol_alias.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    _write_daily(
        root,
        PUFA,
        [_bar(T1, 10.0), _bar(T, 11.0), _bar(FUTURE, 99.0)],
    )
    _write_daily(root, PINGAN, [_bar(T, 8.0)])


@pytest.fixture
def seeded(pg: psycopg.Connection, tmp_path: Path) -> tuple[psycopg.Connection, Path]:
    _seed(pg, tmp_path)
    return pg, tmp_path


def _repo(tmp_path: Path, connect: Callable[[], psycopg.Connection]) -> PgRepository:
    return PgRepository(tmp_path, connect_fn=connect)


def _client(repo: PgRepository) -> TestClient:
    return TestClient(create_app(repo, static_dir=Path("/nonexistent-dist")))


def _fake_table():
    return all_tables(
        [{"symbol": symbol, "name": name} for symbol, name, _, _ in STOCKS],
        ALIASES,
    )


# ---------------------------------------------------------------- 导入解析（离线）


def test_tokenize_skips_comments_headers_and_splits_csv() -> None:
    text = "# 我的自选\n代码,名称\n600000\n600000.SH\nSH600000\n浦发银行\n"
    tokens = tokenize_import(text)
    assert tokens == ["600000", "600000.SH", "SH600000", "浦发银行"]


def test_tokenize_strips_utf8_bom_from_excel_csv() -> None:
    tokens = tokenize_import('\ufeff代码,名称\n\ufeff600000\n"\ufeff600519.SH"')
    assert tokens == ["600000", "600519.SH"]


def test_resolve_import_exact_code_name_alias_dedupe() -> None:
    text = "\n".join(
        [
            "# 自选",
            "代码,名称",
            "600000",
            "600000.SH",
            "sh600000",
            "浦发银行",
            "茅台",
            "600001.SH",
            "000001,平安银行",
        ]
    )
    result = resolve_import(text, _fake_table())
    assert result.symbols == (PUFA, MAOTAI, DUP_A, PINGAN)
    assert result.matched["600000"] == PUFA
    assert result.matched["浦发银行"] == PUFA
    assert result.matched["茅台"] == MAOTAI
    assert result.matched["sh600000"] == PUFA
    assert result.unknown == ()
    assert result.ambiguous == ()
    assert result.to_dict()["symbols"] == [PUFA, MAOTAI, DUP_A, PINGAN]


def test_resolve_import_reports_unknown_and_ambiguous_without_dropping() -> None:
    text = "重复名称\n同名别名\nNOPE\n600000.SH,浦发银行,备注列\n600999.SH 不存在"
    result = resolve_import(text, _fake_table())
    assert result.symbols == (PUFA,)
    assert result.unknown == ("NOPE", "备注列", "600999.SH", "不存在")
    ambiguous = {item["token"]: item["candidates"] for item in result.ambiguous}
    assert ambiguous["重复名称"] == [DUP_B, DUP_A]
    assert ambiguous["同名别名"] == [PINGAN, PUFA]


def test_resolve_symbol_unique_vs_ambiguous() -> None:
    table = _fake_table()
    assert resolve_symbol("600000", table) == (PUFA, ())
    assert resolve_symbol("600000.sh", table) == (PUFA, ())
    assert resolve_symbol("600000.SS", table) == (None, ())
    assert resolve_symbol("重复名称", table) == (None, (DUP_B, DUP_A))
    assert resolve_symbol("", table) == (None, ())


# ---------------------------------------------------------------- 存储（真库）


def test_store_add_is_idempotent_and_note_semantics(
    pg: psycopg.Connection, seeded: tuple[psycopg.Connection, Path]
) -> None:
    created = add_item(pg, PUFA, "核心持仓")
    assert created["created"] is True
    assert created["note"] == "核心持仓"
    assert created["name"] == "浦发银行"

    kept = add_item(pg, PUFA)
    assert kept["created"] is False
    assert kept["note"] == "核心持仓"

    cleared = add_item(pg, PUFA, "")
    assert cleared["note"] == ""
    assert list_items(pg)[0]["symbol"] == PUFA


def test_store_add_many_order_and_existing(seeded: tuple[psycopg.Connection, Path]) -> None:
    pg, _ = seeded
    add_item(pg, PINGAN, "先有")
    result = add_many(pg, [PUFA, PINGAN, PUFA, MAOTAI])
    assert result == {"added": [PUFA, MAOTAI], "existing": [PINGAN]}
    assert get_item(pg, PINGAN)["note"] == "先有"
    assert remove_item(pg, PUFA) is True
    assert remove_item(pg, PUFA) is False


def test_same_symbol_can_belong_to_multiple_groups(
    seeded: tuple[psycopg.Connection, Path],
) -> None:
    pg, _ = seeded
    add_item(pg, PUFA, "默认备注")
    group = create_group(pg, "核心观察")
    add_item(pg, PUFA, "分组备注", group["group_id"])

    assert get_item(pg, PUFA)["note"] == "默认备注"
    assert get_item(pg, PUFA, group["group_id"])["note"] == "分组备注"
    assert len(list_items(pg)) == 1
    assert len(list_items(pg, group["group_id"])) == 1
    added = [item for item in membership(pg, PUFA) if item["added"]]
    assert len(added) == 2

    delete_group(pg, group["group_id"], "move")
    assert len(list_items(pg)) == 1
    assert remove_item(pg, PUFA) is True


# ---------------------------------------------------------------- 聚合卡片（PIT）


def test_build_watchlist_aggregates_all_sources(seeded: tuple[psycopg.Connection, Path]) -> None:
    pg, root = seeded
    add_item(pg, PUFA, "核心")
    add_item(pg, PINGAN)
    payload = build_watchlist(pg, root, T)

    assert payload["as_of"] == T.isoformat()
    assert payload["missing"] == []
    items = {item["symbol"]: item for item in payload["items"]}

    pufa = items[PUFA]
    assert pufa["name"] == "浦发银行"
    assert pufa["note"] == "核心"
    assert pufa["close"] == pytest.approx(11.0)
    assert pufa["prev_close"] == pytest.approx(10.0)
    assert pufa["pct_change"] == pytest.approx(0.1)
    assert pufa["signal"]["trade_date"] == T.isoformat()
    assert pufa["signal"]["score"] == pytest.approx(0.9)
    assert pufa["signal"]["rank"] == 2
    assert pufa["decision"]["conclusion"] == "关注"
    assert pufa["decision"]["levels"]["stop"] == pytest.approx(9.5)
    assert "basis" in pufa["decision"]["levels"]
    assert pufa["news"]["count_7d"] == 2
    assert pufa["news"]["latest_title"] == "T 新闻"
    assert pufa["llm"] == {
        "trade_date": T.isoformat(),
        "status": "ok",
        "conclusion": "看多",
    }

    pingan = items[PINGAN]
    assert pingan["close"] == pytest.approx(8.0)
    assert pingan["prev_close"] is None
    assert pingan["pct_change"] is None
    assert pingan["signal"]["rank"] == 3
    assert pingan["decision"]["conclusion"] == "观察"
    assert pingan["news"]["count_7d"] == 1
    assert pingan["llm"]["status"] == "disabled"
    assert pingan["llm"]["conclusion"] is None


def test_build_watchlist_hides_future_rows(seeded: tuple[psycopg.Connection, Path]) -> None:
    pg, root = seeded
    add_item(pg, PUFA)
    payload = build_watchlist(pg, root, T1)
    item = payload["items"][0]

    assert item["close"] == pytest.approx(10.0)
    assert item["prev_close"] is None
    assert item["signal"]["trade_date"] == T1.isoformat()
    assert item["signal"]["score"] == pytest.approx(0.99)
    assert item["signal"]["rank"] == 1
    assert item["decision"]["conclusion"] == "老结论"
    assert item["news"]["count_7d"] == 1  # 11-03 起：11-01 与 T 的新闻均在窗外
    assert item["news"]["latest_title"] == "T-1 新闻"
    assert item["llm"]["conclusion"] == "看空"


def test_build_watchlist_defaults_to_latest_open_day(
    pg: psycopg.Connection, seeded: tuple[psycopg.Connection, Path]
) -> None:
    _, root = seeded
    assert latest_open_date(pg, date(2026, 11, 12)) == T
    add_item(pg, PUFA)
    payload = build_watchlist(pg, root)
    assert payload["as_of"] == T.isoformat()
    assert payload["items"][0]["close"] == pytest.approx(11.0)


def test_build_watchlist_missing_sources_are_reported(
    pg: psycopg.Connection, seeded: tuple[psycopg.Connection, Path]
) -> None:
    _, root = seeded
    with pg.cursor() as cur:
        cur.execute(
            "TRUNCATE strategy_config, strategy_signal, decision_report, news_item, llm_analysis"
        )
    add_item(pg, MAOTAI)
    payload = build_watchlist(pg, root, T)
    assert payload["items"][0]["close"] is None
    assert payload["items"][0]["signal"] is None
    assert payload["items"][0]["news"] == {"count_7d": 0, "latest_title": None, "latest_at": None}
    assert payload["missing"] == ["daily", "signal", "decision", "news", "llm"]


def test_build_watchlist_empty_returns_empty(pg: psycopg.Connection, tmp_path: Path) -> None:
    payload = build_watchlist(pg, tmp_path, T)
    assert payload == {"as_of": T.isoformat(), "items": [], "missing": []}


def test_build_watchlist_default_requires_calendar_but_explicit_date_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("quant.watchlist.service.default_group_id", lambda conn, owner_id=None: 1)
    monkeypatch.setattr(
        "quant.watchlist.service.list_items",
        lambda conn, group_id, owner_id=None: [],
    )

    def missing_calendar(conn, on_or_before=None) -> date:
        raise ValueError("交易日历缺失")

    monkeypatch.setattr("quant.watchlist.service.latest_trade_date", missing_calendar)
    with pytest.raises(ValueError, match="交易日历缺失"):
        build_watchlist(object(), tmp_path)

    payload = build_watchlist(object(), tmp_path, T)
    assert payload == {"as_of": T.isoformat(), "items": [], "missing": []}


def test_build_watchlist_makes_no_external_calls(
    seeded: tuple[psycopg.Connection, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    pg, root = seeded
    add_item(pg, PUFA)
    real_lookup = socket.getaddrinfo
    allowed = {"localhost", "127.0.0.1", "::1"}

    def guard(host: str, *args: Any, **kwargs: Any):
        if host not in allowed:
            raise AssertionError(f"自选股聚合不应访问外部主机：{host}")
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guard)
    payload = build_watchlist(pg, root, T)
    assert payload["items"][0]["close"] == pytest.approx(11.0)
    assert payload["items"][0]["signal"]["rank"] == 2


# ---------------------------------------------------------------- API（真库）


def test_api_add_list_delete(
    seeded: tuple[psycopg.Connection, Path], connect: Callable[[], psycopg.Connection]
) -> None:
    _, root = seeded
    client = _client(_repo(root, connect))

    added = client.post("/api/watchlist", json={"symbol": "茅台", "note": "白酒"})
    assert added.status_code == 200
    assert added.json() == {
        "symbol": MAOTAI,
        "name": "贵州茅台",
        "note": "白酒",
        "created": True,
    }

    again = client.post("/api/watchlist", json={"symbol": MAOTAI})
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["note"] == "白酒"

    listing = client.get("/api/watchlist", params={"trade_date": T.isoformat()})
    assert listing.status_code == 200
    body = listing.json()
    assert body["as_of"] == T.isoformat()
    assert [item["symbol"] for item in body["items"]] == [MAOTAI]
    assert body["missing"] == ["daily", "news", "llm"]

    removed = client.delete(f"/api/watchlist/{PUFA}")
    assert removed.status_code == 404
    removed = client.delete(f"/api/watchlist/{MAOTAI}")
    assert removed.status_code == 200
    assert removed.json() == {"symbol": MAOTAI, "removed": True}
    assert client.delete(f"/api/watchlist/{MAOTAI}").status_code == 404


def test_api_list_accepts_real_decision_levels_shape(
    seeded: tuple[psycopg.Connection, Path], connect: Callable[[], psycopg.Connection]
) -> None:
    _, root = seeded
    client = _client(_repo(root, connect))
    assert client.post("/api/watchlist", json={"symbol": PUFA}).status_code == 200

    response = client.get("/api/watchlist", params={"trade_date": T.isoformat()})
    assert response.status_code == 200
    decision = response.json()["items"][0]["decision"]
    assert decision["conclusion"] == "关注"
    assert decision["levels"]["stop"] == pytest.approx(9.5)
    assert decision["levels"]["entry"] is None
    assert "basis" in decision["levels"]


def test_api_add_rejects_unknown_and_ambiguous(
    seeded: tuple[psycopg.Connection, Path], connect: Callable[[], psycopg.Connection]
) -> None:
    _, root = seeded
    client = _client(_repo(root, connect))

    unknown = client.post("/api/watchlist", json={"symbol": "NOPE"})
    assert unknown.status_code == 404

    ambiguous = client.post("/api/watchlist", json={"symbol": "重复名称"})
    assert ambiguous.status_code == 404
    assert str(DUP_B) in ambiguous.json()["detail"]
    assert str(DUP_A) in ambiguous.json()["detail"]


def test_api_import_and_validation(
    seeded: tuple[psycopg.Connection, Path], connect: Callable[[], psycopg.Connection]
) -> None:
    _, root = seeded
    client = _client(_repo(root, connect))

    first = client.post(
        "/api/watchlist/import",
        json={"text": "600000\n茅台\n重复名称\nNOPE\n600000"},
    )
    assert first.status_code == 200
    body = first.json()
    assert body["added"] == [
        {"symbol": PUFA, "name": "浦发银行"},
        {"symbol": MAOTAI, "name": "贵州茅台"},
    ]
    assert body["existing"] == []
    assert body["unknown"] == ["NOPE"]
    assert body["ambiguous"] == [{"token": "重复名称", "candidates": [DUP_B, DUP_A]}]

    second = client.post("/api/watchlist/import", json={"text": "600000,600519.SH"})
    assert second.status_code == 200
    assert second.json()["added"] == []
    assert [item["symbol"] for item in second.json()["existing"]] == [PUFA, MAOTAI]

    assert client.post("/api/watchlist/import", json={"text": ""}).status_code == 422
    assert client.post("/api/watchlist", json={"symbol": ""}).status_code == 422


def test_api_repository_remove_unknown_raises(
    seeded: tuple[psycopg.Connection, Path], connect: Callable[[], psycopg.Connection]
) -> None:
    _, root = seeded
    repo = _repo(root, connect)
    with pytest.raises(NotFound):
        repo.watchlist_remove("600000.SH")
