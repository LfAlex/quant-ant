"""PG 连接：从 Settings.database_url 建立 psycopg 连接。"""

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg.connection import Connection

from quant.core.config import get_settings


def connect() -> Connection:
    return psycopg.connect(get_settings().database_url)


@contextmanager
def get_conn() -> Iterator[Connection]:
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def require_row[Row](row: Row | None) -> Row:
    """Enforce the single-row contract for aggregates and INSERT ... RETURNING."""
    if row is None:
        raise RuntimeError("数据库未返回预期记录")
    return row
