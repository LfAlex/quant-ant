"""票 57：榜单落库必须是整集替换——重算出的新榜不能和旧榜并在库里。

这组测试跑**真实 PG**：临时表用同名遮蔽 `public` 里的真表（PG 把 `pg_temp` 恒放置于
search_path 之首），会话结束自动消失，生产表一行都不会被动到。必须用真库的原因是
删除路径 mock 不出来——`int(cur.rowcount)`、`NOT (symbol = ANY(%s))`、jsonb 回填列的保留
都得真执行一遍才算数。本机连不上 PG 时整组 skip（skip ≠ 通过：票面记的是本机实测通过数）。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from quant.pipeline.freshness import check_signals
from quant.strategy.engine import Signal
from quant.strategy.store import BoardMismatch, save_signals
from scripts.audit_signal_ghosts import GhostPartition

TD = date(2026, 10, 30)
STRATEGY = 901

_DDL = (
    """
    CREATE TEMP TABLE strategy_signal (
      id                   bigserial PRIMARY KEY,
      strategy_id          integer NOT NULL,
      trade_date           date NOT NULL,
      symbol               varchar(16) NOT NULL,
      score                numeric(12,6),
      weight               numeric(12,6),
      reason_codes         jsonb,
      factor_contributions jsonb,
      entry_date           date,
      entry_price          numeric(14,6),
      hit_summary          jsonb,
      created_at           timestamptz DEFAULT now(),
      UNIQUE (strategy_id, trade_date, symbol)
    ) ON COMMIT PRESERVE ROWS
    """,
    """
    CREATE TEMP TABLE strategy_config (
      strategy_id serial PRIMARY KEY,
      name        varchar(64) NOT NULL,
      version     integer NOT NULL,
      status      varchar(16) NOT NULL DEFAULT 'draft',
      config      jsonb,
      lineage     jsonb,
      created_at  timestamptz DEFAULT now(),
      UNIQUE (name, version)
    ) ON COMMIT PRESERVE ROWS
    """,
    """
    CREATE TEMP TABLE pipeline_run (
      run_id             bigserial PRIMARY KEY,
      trade_date         date NOT NULL,
      data_snapshot_date date NOT NULL,
      mode               varchar(16) NOT NULL DEFAULT 'manual',
      status             varchar(16) NOT NULL,
      steps              jsonb NOT NULL DEFAULT '[]'::jsonb,
      error              text,
      started_at         timestamptz DEFAULT now(),
      finished_at        timestamptz,
      UNIQUE (trade_date, data_snapshot_date)
    ) ON COMMIT PRESERVE ROWS
    """,
)


def _board(symbols: list[str], *, trade_date: date = TD, weight: float = 0.5) -> list[Signal]:
    return [
        Signal(
            trade_date=trade_date,
            symbol=symbol,
            rank=rank,
            score=1.0 - 0.01 * rank,
            weight=weight,
            factor_contributions={"momentum_20": 0.5},
            reason_codes=["momentum_20"],
        )
        for rank, symbol in enumerate(symbols, start=1)
    ]


@pytest.fixture(scope="module")
def pg() -> Iterator[Any]:
    from quant.core.db import connect  # 需要 .env 里的 database_url

    try:
        conn = connect()
    except Exception as exc:  # noqa: BLE001 - 没有 PG 就整组跳过，不能算通过
        pytest.skip(f"无 PG 连接：{type(exc).__name__}: {exc}")
    with conn.cursor() as cur:
        for statement in _DDL:
            cur.execute(statement)
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def clean(pg: Any) -> Iterator[None]:
    pg.execute("DELETE FROM strategy_signal")
    pg.execute("DELETE FROM strategy_config")
    pg.execute("DELETE FROM pipeline_run")
    pg.commit()
    yield
    pg.rollback()


def _symbols(pg: Any, trade_date: date = TD) -> list[str]:
    rows = pg.execute(
        "SELECT symbol FROM strategy_signal WHERE trade_date = %s ORDER BY symbol",
        (trade_date,),
    ).fetchall()
    return [str(row[0]) for row in rows]


# ---- 整集替换 ----


def test_republish_drops_symbols_that_left_the_board(pg: Any) -> None:
    """票面 (a)：先 30 只再 29 只 ⇒ 库里恰 29 行，掉出的那只消失。"""
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ", "300750.SZ"]))
    write = save_signals(pg, STRATEGY, TD, _board(["600519.SH", "300750.SZ"]))
    pg.commit()

    assert (write.inserted, write.deleted) == (2, 1)
    assert _symbols(pg) == ["300750.SZ", "600519.SH"]


def test_empty_board_clears_the_day_instead_of_keeping_the_old_one(pg: Any) -> None:
    """票面 (b)：空榜是结论，不是「什么都没写」——旧行必须清空（票 53 的 0 候选场景）。"""
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    write = save_signals(pg, STRATEGY, TD, [])
    pg.commit()

    assert (write.inserted, write.deleted) == (0, 2)
    assert _symbols(pg) == []


def test_replaying_the_same_board_deletes_nothing(pg: Any) -> None:
    """票面 (c)：重放同一份榜 ⇒ 集合不变、deleted=0（这才是注释里那句「幂等」的边界）。"""
    board = _board(["600519.SH", "000001.SZ"])
    save_signals(pg, STRATEGY, TD, board)
    before = pg.execute("SELECT symbol, created_at FROM strategy_signal ORDER BY symbol").fetchall()
    write = save_signals(pg, STRATEGY, TD, board)
    pg.commit()

    assert write.deleted == 0
    assert pg.execute("SELECT count(*) FROM strategy_signal").fetchone()[0] == 2
    # 未被掉出榜单的行不重建：created_at 不动，「同一天被写过几次」的法医证据才留得住
    assert (
        pg.execute("SELECT symbol, created_at FROM strategy_signal ORDER BY symbol").fetchall()
        == before
    )


def test_surviving_rows_keep_the_backfilled_hit_columns(pg: Any) -> None:
    """仍在榜的行只 upsert 分数/权重，票 22/36 事后回填的列不能被整集替换抹掉。"""
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    pg.execute(
        "UPDATE strategy_signal SET entry_date = %s, hit_summary = %s::jsonb "
        "WHERE symbol = '600519.SH'",
        (date(2026, 10, 31), Jsonb({"t5_return": 0.02})),
    )
    pg.commit()

    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "300750.SZ"], weight=0.3))
    pg.commit()

    row = pg.execute(
        "SELECT entry_date, hit_summary, weight FROM strategy_signal WHERE symbol = '600519.SH'"
    ).fetchone()
    assert row[0] == date(2026, 10, 31)
    assert row[1] == {"t5_return": 0.02}
    assert float(row[2]) == pytest.approx(0.3)


def test_republish_also_cleans_a_pre_existing_ghost(pg: Any) -> None:
    """修复前留下的幽灵行：直接插一行不在榜上的，重算一次发布就该把它带走。"""
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    pg.execute(
        "INSERT INTO strategy_signal (strategy_id, trade_date, symbol, score, weight) "
        "VALUES (%s, %s, '301606.SZ', 0.959, 0.5)",
        (STRATEGY, TD),
    )
    pg.commit()

    write = save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    pg.commit()

    assert write.deleted == 1
    assert _symbols(pg) == ["000001.SZ", "600519.SH"]


# ---- 写前/写后门禁 ----


def test_transaction_failure_leaves_the_previous_board(pg: Any) -> None:
    """票面 (d)：中途失败回滚成旧榜，不留半榜（save_signals 自己不做 commit）。"""
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    pg.commit()

    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "300750.SZ"]))
    pg.rollback()

    assert _symbols(pg) == ["000001.SZ", "600519.SH"]


def test_signals_of_another_trade_date_are_rejected(pg: Any) -> None:
    """删除按 (strategy, trade_date) 做，榜里混进别的交易日就该在写之前拦住。"""
    save_signals(pg, STRATEGY, TD, _board(["600519.SH"]))
    pg.commit()
    with pytest.raises(ValueError, match="其他交易日"):
        save_signals(pg, STRATEGY, TD, _board(["000001.SZ"], trade_date=date(2026, 10, 29)))
    pg.rollback()

    assert _symbols(pg) == ["600519.SH"]


def test_duplicate_symbol_in_board_is_rejected(pg: Any) -> None:
    with pytest.raises(ValueError, match="同一标的出现多次"):
        save_signals(pg, STRATEGY, TD, _board(["600519.SH", "600519.SH"]))


class _ReadOnlyCursor:
    """替身：写完后回读多出一只不在榜上的标的 ⇒ 触发写后门禁。"""

    def __init__(self, stored: list[str]) -> None:
        self.stored = stored
        self.rowcount = 0
        self._rows: list[tuple[str]] = []

    def __enter__(self) -> _ReadOnlyCursor:
        return self

    def __exit__(self, *_: Any) -> None:
        return None

    def execute(self, statement: str, params: Any = None) -> None:
        if "SELECT symbol FROM strategy_signal" in statement:
            self._rows = [(symbol,) for symbol in self.stored]

    def fetchall(self) -> list[tuple[str]]:
        return self._rows


class _ConnWithIntruder:
    def __init__(self, stored: list[str]) -> None:
        self.stored = stored

    def cursor(self) -> _ReadOnlyCursor:
        return _ReadOnlyCursor(self.stored)


def test_write_after_read_mismatch_names_the_intruder() -> None:
    """票面 (e)：库里凭空多一只 ⇒ 报错并点名，绝不静默并榜。"""
    fake = _ConnWithIntruder(["600519.SH", "301606.SZ"])
    with pytest.raises(BoardMismatch, match="301606.SZ"):
        save_signals(fake, STRATEGY, TD, _board(["600519.SH"]))  # type: ignore[arg-type]


# ---- 新鲜度：集合级比对 ----


def _seed_publish(pg: Any, *, name: str, board_rows: int) -> None:
    pg.execute(
        "INSERT INTO strategy_config (strategy_id, name, version, status) "
        "VALUES (%s, %s, 3, 'active')",
        (STRATEGY, name),
    )
    pg.execute(
        "INSERT INTO pipeline_run (trade_date, data_snapshot_date, status, steps) "
        "VALUES (%s, %s, 'done', %s::jsonb)",
        (
            TD,
            TD,
            Jsonb([{"name": "publish", "detail": {"published": {name: board_rows}}}]),
        ),
    )


def test_freshness_flags_board_wider_than_the_published_one(pg: Any) -> None:
    """库里 3 行、当日 publish 只记了 2 行 ⇒ 多出来的必是旧行，新鲜度不许放行。"""
    _seed_publish(pg, name="机构抱团", board_rows=2)
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    pg.execute(
        "INSERT INTO strategy_signal (strategy_id, trade_date, symbol, score, weight) "
        "VALUES (%s, %s, '301606.SZ', 0.9, 0.5)",
        (STRATEGY, TD),
    )
    pg.commit()

    check = check_signals(pg, TD, [STRATEGY])
    assert check.ok is False
    assert "旧行未清" in check.detail
    assert "机构抱团" in check.detail


def test_freshness_passes_when_stored_matches_published(pg: Any) -> None:
    _seed_publish(pg, name="机构抱团", board_rows=2)
    save_signals(pg, STRATEGY, TD, _board(["600519.SH", "000001.SZ"]))
    pg.commit()

    check = check_signals(pg, TD, [STRATEGY])
    assert check.ok is True
    assert "旧行未清" not in check.detail


# ---- 清账脚本的判定口径（纯逻辑，不碰库） ----


def _partition(**overrides: Any) -> GhostPartition:
    base: dict[str, Any] = {
        "strategy_id": STRATEGY,
        "name": "机构抱团",
        "trade_date": TD,
        "rows": 18,
        "publishes": 2,
        "weight_sum": 1.000008,
        "uniform_weight": 0.055556,
        "board_rows": 18,
    }
    base.update(overrides)
    return GhostPartition(**base)


def test_publish_record_outvotes_the_equal_weight_heuristic() -> None:
    """库里 18 == publish 18，但 18×0.055556=1.000008：等权启发式会假阳性，不许推翻精确比对。"""
    assert _partition().proven is False
    assert _partition().needs_attention is False
    assert "一致" in _partition().verdict


def test_equal_weight_heuristic_only_when_no_publish_record() -> None:
    """拿不到 publish 记录时才用等权启发式；容差按行数放大，31 行 × 1/30 才是真多写。"""
    assert _partition(rows=31, board_rows=None, uniform_weight=1 / 30).proven is True
    assert _partition(rows=30, board_rows=None, uniform_weight=1 / 30).proven is False
    assert _partition(rows=31, board_rows=30).proven is True
    assert _partition(rows=30, board_rows=31).proven is False


def test_missing_publish_record_is_not_a_pass() -> None:
    """未验证 ≠ 通过：没有 publish 记录可对 ⇒ 需要处理，不能当干净。"""
    partition = _partition(board_rows=None, uniform_weight=None)
    assert partition.needs_attention is True
    assert "无法证伪" in partition.verdict
