#!/usr/bin/env python
"""迁移后自检：证明「代码 + 数据库 + parquet」三者在新机上真的对得上。

只读——不写任何业务表。基线是源机 2026-11-13 打包时的实测值（HEAD `0009a55`）。

用法（在仓库目录里，用仓库的 venv）：
    .venv/bin/python /path/to/quant-ant-migrate-20261113/verify_migration.py
    .venv/bin/python .../verify_migration.py --with-api      # 追加 API 进程内冒烟
    .venv/bin/python .../verify_migration.py --repo ~/quant-ant --allow-row-drift
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

SNAPSHOT_HEAD = "0009a55"
EXPECTED_TABLES = 43
EXPECTED_DAILY_FILES = 60376
EXPECTED_FACTOR_FILES = 15976
EXPECTED_SIGNAL_DATE = "2026-10-30"
EXPECTED_DAILY_MAX = "2026-10-30"
SAMPLE_SYMBOL = "600000.SH"

# 源机 2026-11-13 打包时的逐表行数
EXPECTED_ROWS = {
    "agent_session": 0,
    "agent_turn": 0,
    "backtest_run": 1,
    "board_snapshot": 0,
    "concept_member": 10619,
    "confirm_event": 5,
    "corporate_event": 60683,
    "corporate_event_attempt": 11846,
    "corporate_event_ruling": 33,
    "corporate_event_source": 116350,
    "daily_valuation": 321093,
    "data_correction_log": 47,
    "decision_report": 1,
    "delisting_info": 337,
    "experiment_log": 1,
    "factor_lifecycle_log": 16,
    "factor_lineage": 84,
    "factor_registry": 27,
    "financial_report": 207720,
    "fund_flow": 5220,
    "limit_pool": 1169,
    "llm_analysis": 0,
    "llm_claim_check": 0,
    "llm_outcome_check": 0,
    "manual_override_log": 0,
    "margin_trading_detail": 42255,
    "market_rule": 3,
    "news_fetch_attempt": 0,
    "news_item": 0,
    "next_day_confirm": 93,
    "notify_log": 2,
    "pipeline_run": 1,
    "stock": 5912,
    "stock_status": 539375,
    "strategy_config": 24,
    "strategy_signal": 270,
    "sw_industry_map": 5221,
    "tca_record": 5,
    "top_traders": 166841,
    "trade_calendar": 13162,
    "trading_order": 2,
    "trading_order_transition": 7,
    "watchlist_item": 0,
}

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{f' — {detail}' if detail else ''}")
    return bool(ok)


def find_repo(explicit: Path | None) -> Path:
    if explicit:
        return explicit.expanduser().resolve()
    candidates = [
        Path.cwd(),
        Path(__file__).resolve().parent,
        Path(__file__).resolve().parent / "quant-ant",
    ]
    candidates += list(Path(__file__).resolve().parent.parent.glob("quant-ant*"))
    for candidate in candidates:
        if (candidate / "quant" / "core" / "config.py").exists():
            return candidate.resolve()
    raise SystemExit("找不到仓库根（缺 quant/core/config.py），请用 --repo 指定")


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    return done.stdout.strip()


def check_code(repo: Path) -> None:
    head = git(repo, "rev-parse", "--short", "HEAD")
    check("git HEAD 一致", head == SNAPSHOT_HEAD, f"HEAD={head} 期望={SNAPSHOT_HEAD}")
    dirty = [line for line in git(repo, "status", "--porcelain").splitlines() if line]
    check(
        "工作区未提交改动仍在（没被 clean/reset 掉）",
        len(dirty) >= 200,
        f"{len(dirty)} 项；源机为 221 项，若明显变小说明做过销毁性 git 操作",
    )
    for required in (
        "scripts/bootstrap_db.sql",
        "quant/watchlist/service.py",
        "web/src/pages/WatchlistPage.jsx",
        "requirements-macos.lock",
        "data/daily",
    ):
        check(f"路径存在 {required}", (repo / required).exists())


def check_imports() -> None:
    for module in ("akshare", "pyarrow", "psycopg", "rqalpha", "reportlab", "fastapi"):
        try:
            __import__(module)
            ok, detail = True, ""
        except Exception as error:  # noqa: BLE001 - 自检要如实报告导入失败原因
            ok, detail = False, f"{type(error).__name__}: {error}"
        check(f"导入 {module}", ok, detail)
    try:
        from quant.api.app import create_app  # noqa: F401
        from quant.watchlist.importer import resolve_import  # noqa: F401
        from quant.watchlist.service import build_watchlist  # noqa: F401

        check("导入 quant.api / quant.watchlist", True)
    except Exception as error:  # noqa: BLE001
        check("导入 quant.api / quant.watchlist", False, f"{type(error).__name__}: {error}")


def resolve_dsn(explicit: str | None) -> str:
    if explicit:
        return explicit
    if os.environ.get("QUANT_DATABASE_URL"):
        return os.environ["QUANT_DATABASE_URL"]
    try:
        from quant.core.config import get_settings

        return str(get_settings().database_url)
    except Exception:  # noqa: BLE001 - 配置不可用时退回本机默认实例
        return "postgresql://quant:quant@localhost:5432/quant"


def check_database(repo: Path, dsn: str, allow_drift: bool) -> bool:
    import psycopg

    try:
        conn = psycopg.connect(dsn)
    except Exception as error:  # noqa: BLE001
        return check("数据库可连接", False, f"{type(error).__name__}: {error}")

    with conn, conn.cursor() as cur:
        tables = [
            row[0]
            for row in cur.execute(
                "select tablename from pg_tables where schemaname='public' order by 1"
            ).fetchall()
        ]
        check(
            "数据库可连接 + 表数量",
            len(tables) == EXPECTED_TABLES,
            f"{len(tables)} 张（期望 {EXPECTED_TABLES}）",
        )
        missing = sorted(set(EXPECTED_ROWS) - set(tables))
        check(
            "票 60–66 新表齐全",
            not missing,
            f"缺失：{missing}"
            if missing
            else "含 watchlist_item/decision_report/news_item/llm_*/*agent*",
        )
        extra = sorted(set(tables) - set(EXPECTED_ROWS))
        if extra:
            print(f"       （多出的表，可能是新机自建：{extra}）")

        drift, absent = [], []
        for table, expected in EXPECTED_ROWS.items():
            if table not in tables:
                absent.append(table)
                continue
            actual = cur.execute(f'select count(*) from public."{table}"').fetchone()[0]
            if actual != expected:
                drift.append((table, expected, actual))
        ok_rows = not absent and (allow_drift or not drift)
        detail = f"{sum(EXPECTED_ROWS.values()):,} 行为基线"
        if absent:
            detail += f"；缺表 {absent}"
        if drift:
            detail += "；差异 " + "，".join(f"{t} {e:,}→{a:,}" for t, e, a in drift[:8])
            if len(drift) > 8:
                detail += f" 等 {len(drift)} 张"
            detail += "（--allow-row-drift 可容忍）" if allow_drift else ""
        check("逐表行数对得上", ok_rows, detail)

        signal_date = cur.execute("select max(trade_date)::text from strategy_signal").fetchone()[0]
        check("策略信号日期", signal_date == EXPECTED_SIGNAL_DATE, f"{signal_date}")
        cal = cur.execute(
            "select min(cal_date)::text, max(cal_date)::text, count(*) from trade_calendar"
        ).fetchone()
        check(
            "交易日历厚度",
            bool(cal) and cal[2] > 10000 and cal[1] >= "2026-12-01",
            f"{cal[0]} → {cal[1]}（{cal[2]:,} 行）",
        )
        card = cur.execute(
            "select count(*) from decision_report where trade_date <= current_date"
        ).fetchone()[0]
        check("决策报告可读（jsonb 未损坏）", card >= 1, f"{card} 份")
    conn.close()
    return True


def check_parquet(data_dir: Path) -> None:
    daily = list((data_dir / "daily").rglob("*.parquet"))
    check(
        "data/daily parquet 数量",
        len(daily) == EXPECTED_DAILY_FILES,
        f"{len(daily):,} 个（期望 {EXPECTED_DAILY_FILES:,}）",
    )
    factors_dir = data_dir / "factors"
    factors = list(factors_dir.rglob("*.parquet")) if factors_dir.exists() else []
    check(
        "data/factors parquet 数量",
        len(factors) == EXPECTED_FACTOR_FILES,
        f"{len(factors):,} 个（期望 {EXPECTED_FACTOR_FILES:,}）",
    )
    try:
        from quant.data.store import read_daily

        frame = read_daily(data_dir, SAMPLE_SYMBOL)
        latest = str(frame["date"].max())[:10] if frame is not None and len(frame) else "-"
        check(
            f"读 {SAMPLE_SYMBOL} 日线",
            latest >= EXPECTED_DAILY_MAX,
            f"{len(frame) if frame is not None else 0} 行，最新 {latest}",
        )
    except Exception as error:  # noqa: BLE001
        check(f"读 {SAMPLE_SYMBOL} 日线", False, f"{type(error).__name__}: {error}")

    aliases = data_dir / "symbol_alias.csv"
    print(
        f"       别名文件：{'存在' if aliases.exists() else '不存在（可选，缺失只影响别名导入）'}"
    )


def check_watchlist(repo: Path, data_dir: Path, dsn: str) -> None:
    import psycopg

    from quant.watchlist.importer import resolve_import
    from quant.watchlist.service import build_watchlist, latest_open_date

    table_text = "600000\n600519.SH\nSH600036\n平安银行"
    resolved = resolve_import(table_text, _symbol_table(data_dir, dsn))
    check(
        "导入解析（代码三种写法 + 名称）",
        len(resolved.symbols) == 4 and not resolved.unknown and not resolved.ambiguous,
        f"resolved={resolved.symbols} unknown={resolved.unknown}",
    )
    with psycopg.connect(dsn) as conn:
        as_of = latest_open_date(conn)
        payload = build_watchlist(conn, data_dir)
        quotes = [item for item in payload["items"] if item.get("close") is not None]
        check(
            "自选股聚合链路可跑（只读）",
            payload["as_of"] == as_of.isoformat() and len(quotes) == len(payload["items"]),
            f"as_of={payload['as_of']} items={len(payload['items'])} 有行情={len(quotes)}"
            f" missing={payload['missing']}（自选清单为空时 items=0 属正常）",
        )


def _symbol_table(data_dir: Path, dsn: str | None):
    import psycopg

    from quant.watchlist.importer import load_symbol_table

    with psycopg.connect(dsn) as conn:
        return load_symbol_table(conn, data_dir / "symbol_alias.csv")


def check_api(repo: Path, data_dir: Path) -> None:
    try:
        from fastapi.testclient import TestClient

        from quant.api.app import create_app
    except Exception as error:  # noqa: BLE001
        check("API 冒烟可启动", False, f"{type(error).__name__}: {error}")
        return
    client = TestClient(create_app(static_dir=None, data_dir=data_dir))
    for path in (
        "/healthz",
        "/api/watchlist",
        "/api/symbols/search?q=600519",
        "/api/strategies",
        "/api/factors/registry",
        "/api/signals?strategy_id=2&date=2026-10-30",
        "/api/pipeline/runs",
        "/api/reports/index",
    ):
        try:
            response = client.get(path)
            check(f"GET {path}", response.status_code == 200, f"HTTP {response.status_code}")
        except Exception as error:  # noqa: BLE001
            check(f"GET {path}", False, f"{type(error).__name__}: {error}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="quant-ant 迁移包自检（只读）")
    parser.add_argument("--repo", type=Path, default=None, help="仓库根（默认自动探测）")
    parser.add_argument(
        "--data-dir", type=Path, default=None, help="Parquet 数据目录（默认 <repo>/data）"
    )
    parser.add_argument(
        "--dsn", default=None, help="PostgreSQL DSN（默认取 QUANT_DATABASE_URL / 应用配置）"
    )
    parser.add_argument("--with-api", action="store_true", help="追加进程内 API 冒烟（需 httpx）")
    parser.add_argument(
        "--allow-row-drift",
        action="store_true",
        help="行数差异只报告不判失败（新机跑过抓取/日终后使用）",
    )
    args = parser.parse_args(argv)

    repo = find_repo(args.repo)
    data_dir = (args.data_dir or repo / "data").expanduser().resolve()
    sys.path.insert(0, str(repo))
    os.chdir(repo)
    print(f"仓库：{repo}\n数据：{data_dir}\n")

    check_code(repo)
    check_imports()
    dsn = resolve_dsn(args.dsn)
    # 归档里故意不含 .env：让 API 冒烟在没建 .env 时也能起来
    os.environ.setdefault("QUANT_DATABASE_URL", dsn)
    db_ok = check_database(repo, dsn, args.allow_row_drift)
    check_parquet(data_dir)
    if db_ok:
        check_watchlist(repo, data_dir, dsn)
    if args.with_api and db_ok:
        check_api(repo, data_dir)

    failed = [name for name, ok, _ in results if not ok]
    print(
        f"\n合计 {len(results)} 项：{len(results) - len(failed)} 通过 / {len(failed)} 失败"
        + (f"\n失败项：{', '.join(failed)}" if failed else "\n迁移包与源机一致。")
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
