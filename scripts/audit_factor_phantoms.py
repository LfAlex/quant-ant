"""幽灵值体检：逐因子报告「因子有值 ∩ 当日无 bar」的标的数与占比（票 54）。

用法：
  .venv/bin/python -m scripts.audit_factor_phantoms --date 2026-10-30
  .venv/bin/python -m scripts.audit_factor_phantoms --date 2025-09-01 2026-10-30 --json logs/x.json
  .venv/bin/python -m scripts.audit_factor_phantoms --range 2023-01-03 2026-10-30
  .venv/bin/python -m scripts.audit_factor_phantoms --date 2026-10-30 --cost

`--range` 逐日扫全部已存分区；`--cost` 附带两种整改方式各自的样本代价对照。

退出码：0 = 量价类幽灵值为 0（基本面类只报告）；1 = 仍有缺陷；2 = 无法判定（当日没有日线分区）。
`--report-only` 让体检只打印不判失败，用于整改前的现场留档。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant.core.db import get_conn
from quant.factor.diagnostics import PhantomAudit, phantom_values
from quant.factor.registry import CATEGORY_TECH, list_factors
from quant.factor.storage import factor_path

# 因子 → (输入列, 全窗口所需行数)：`min_periods=window` 这条备选路线要看的就是这个数。
# 行数按「含今日的连续行」计：pct_change(k) 要 k+1 行，rolling(k) 要 k 行；
# rsi_14 的 ewm 近似按「14 个有效 delta」⇒ 15 行 close（warm-up 口径，非逐位精确）。
WINDOW_SPECS: dict[str, tuple[str, int]] = {
    "momentum_20": ("close", 21),
    "rps_120": ("close", 121),
    "rps_breakout": ("close", 121),
    "rsi_14": ("close", 15),
    "turnover_low": ("turnover_rate", 20),
    "ma_cross": ("close", 20),
    "turnover_5d": ("turnover_rate", 5),
    "volume_ratio_5": ("volume", 20),
}


PANEL_COLUMNS = ("close", "turnover_rate", "volume")


def _read_panel(data_dir: Path, start: date, end: date, column: str) -> pd.DataFrame:
    """把 `daily/year=*` 分区读成 date × symbol 的单字段面板（symbol 取自文件名）。

    列名写死在 `PANEL_COLUMNS` 里而不是拼进 SQL：这三列够算所有量价窗口的输入。
    """
    if column not in PANEL_COLUMNS:
        raise ValueError(f"不支持的输入列 {column!r}，可选 {PANEL_COLUMNS}")
    try:
        import duckdb
    except ImportError:
        raise RuntimeError("DuckDB 未安装，无法读取日线分区") from None

    globs = [
        str(data_dir / "daily" / f"year={year}" / "symbol=*.parquet")
        for year in range(start.year, end.year + 1)
    ]
    conn = duckdb.connect()
    try:
        frame = conn.execute(
            """
            SELECT date,
                   regexp_extract(filename, 'symbol=([^/]+)[.]parquet$', 1) AS symbol,
                   close, turnover_rate, volume
            FROM read_parquet(?, hive_partitioning=true, filename=true)
            WHERE date BETWEEN ? AND ?
            """,
            (globs, start, end),
        ).fetchdf()
    finally:
        conn.close()
    if frame.empty:
        return pd.DataFrame()
    frame["date"] = pd.to_datetime(frame["date"]).dt.date
    wide = frame.pivot(index="date", columns="symbol", values=column)
    return wide.sort_index()


def strict_window_cost(
    data_dir: Path,
    audit: PhantomAudit,
    *,
    lookback_days: int = 430,
) -> list[dict[str, Any]]:
    """对照两种整改方式各自砍掉的标的数。

    bar 掩码只砍「今日无 bar」；`min_periods=window` 还砍掉「今日有 bar，但窗口内
    凑不齐 required 行有效输入」的标的——上市初期样本不全只是其中一部分，老标的
    在窗口里停过一天也算。
    """
    end = audit.trade_date
    start = end - timedelta(days=lookback_days)
    out: list[dict[str, Any]] = []
    cache: dict[str, pd.DataFrame] = {}
    phantom_by_factor = {row.factor: row for row in audit.rows}
    for name, (column, required) in WINDOW_SPECS.items():
        row = phantom_by_factor.get(name)
        if row is None:
            continue
        if column not in cache:
            cache[column] = _read_panel(data_dir, start, end, column)
        panel = cache[column]
        if panel.empty or end not in panel.index:
            out.append({"factor": name, "error": f"{start}~{end} 无 {column} 数据"})
            continue
        history = int((panel.index <= end).sum())
        if history < required:
            out.append({"factor": name, "error": f"面板只有 {history} 行 < 需要 {required} 行"})
            continue
        covered = panel.notna().rolling(required).sum().loc[end]
        had_bar = panel.loc[end].notna()
        strict_only = int(((covered < required) & had_bar).sum())
        out.append(
            {
                "factor": name,
                "category": row.category,
                "input": column,
                "required_rows": required,
                "valued": row.valued,
                "bars_today": int(had_bar.sum()),
                "phantom_masked": row.phantom,
                "strict_window_extra_loss": strict_only,
            }
        )
    return out


def phantom_history(
    data_dir: Path,
    factors: list[str],
    categories: dict[str, str],
    *,
    start: date,
    end: date,
) -> pd.DataFrame:
    """逐 (因子, 日期) 的幽灵计数——`phantom_values` 同一判据的批量 SQL 形态。

    逐日全历史体检要按天扫日线分区，925 天 × 10 秒 = 两个半小时，跑不动；这里改成
    「一年日线建一张 bars 临时表 + 每因子一次反连接」，实测两年半历史约两分钟。
    """
    import duckdb

    conn = duckdb.connect()
    frames: list[pd.DataFrame] = []
    try:
        for year in range(start.year, end.year + 1):
            daily = data_dir / "daily" / f"year={year}"
            if not daily.is_dir():
                continue
            conn.execute(
                """
                CREATE OR REPLACE TEMP TABLE bars AS
                SELECT date, regexp_extract(filename, 'symbol=([^/]+)[.]parquet$', 1) AS symbol
                FROM read_parquet(?, filename=true)
                GROUP BY 1, 2
                """,
                [str(daily / "symbol=*.parquet")],
            )
            for name in factors:
                pattern = str(data_dir / "factors" / name / f"date={year}-*.parquet")
                if not list((data_dir / "factors" / name).glob(f"date={year}-*.parquet")):
                    continue
                frame = conn.execute(
                    """
                    SELECT ? AS factor, f.date::DATE AS trade_date,
                           count(*) AS valued,
                           count(*) FILTER (WHERE b.symbol IS NULL) AS phantom
                    FROM read_parquet(?, filename=true) f
                    LEFT JOIN bars b ON b.date = f.date AND b.symbol = f.symbol
                    GROUP BY 2
                    """,
                    [name, pattern],
                ).fetchdf()
                frames.append(frame)
    finally:
        conn.close()
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    out["trade_date"] = pd.to_datetime(out["trade_date"]).dt.date
    out = out[(out["trade_date"] >= start) & (out["trade_date"] <= end)]
    out["category"] = out["factor"].map(lambda value: categories.get(str(value), "unknown"))
    out["ratio"] = out["phantom"] / out["valued"]
    return out.sort_values(["factor", "trade_date"]).reset_index(drop=True)


def summarize_history(detail: pd.DataFrame) -> list[dict[str, Any]]:
    """把逐日明细压成每因子一行：有幽灵值的天数、总行数、最坏一天。"""
    rows: list[dict[str, Any]] = []
    for (factor, category), group in detail.groupby(["factor", "category"], sort=True):
        bad = group[group["phantom"] > 0]
        worst = group.loc[group["ratio"].idxmax()]
        rows.append(
            {
                "factor": factor,
                "category": category,
                "defect": category == CATEGORY_TECH,
                "dates": len(group),
                "dates_with_phantom": len(bad),
                "phantom_rows": int(group["phantom"].sum()),
                "worst_date": worst["trade_date"].isoformat(),
                "worst_phantom": int(worst["phantom"]),
                "worst_ratio": round(float(worst["ratio"]), 6),
            }
        )
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, nargs="+", default=None)
    parser.add_argument(
        "--range",
        dest="span",
        nargs=2,
        type=date.fromisoformat,
        metavar=("START", "END"),
        default=None,
        help="全历史逐日体检（一条 SQL 一年一批，比逐日扫快一个数量级）",
    )
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--names", nargs="+", default=None, help="只体检这些因子")
    parser.add_argument("--json", type=Path, default=None, help="体检结果落盘路径")
    parser.add_argument(
        "--cost", action="store_true", help="附带「min_periods=window」这条备选路线的样本代价"
    )
    parser.add_argument(
        "--report-only", action="store_true", help="只报告，不因量价类缺陷置失败退出码"
    )
    args = parser.parse_args(argv)
    if not args.date and not args.span:
        raise SystemExit("必须给 --date 或 --range")

    root = Path(args.data_dir)
    with get_conn() as conn:
        specs = list_factors(conn)
    categories = {spec.name: spec.category for spec in specs}
    if args.names:
        names = sorted(set(args.names))
    else:
        names = sorted(spec.name for spec in specs if spec.status == "active")

    payload: dict[str, Any] = {}
    worst = 0
    if args.span:
        start, end = args.span
        detail = phantom_history(root, names, categories, start=start, end=end)
        summary = summarize_history(detail)
        print(f"—— {start}~{end} 逐日幽灵值体检（{len(detail)} 个 因子×日 分区）——")
        print(pd.DataFrame(summary).to_string(index=False))
        payload["history"] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "summary": summary,
            "detail": detail.astype(object).where(detail.notna(), None).to_dict(orient="records"),
        }
        tech_rows = [row for row in summary if row["defect"] and row["phantom_rows"]]
        if tech_rows:
            print(f"！量价类仍有幽灵值：{', '.join(str(row['factor']) for row in tech_rows)}")
            worst = 1
    for trade_date in args.date or []:
        audit = phantom_values(root, trade_date, categories=categories, factor_names=names)
        print(audit.describe())
        for row in audit.rows:
            if row.phantom:
                print(f"    ↳ {row.factor} 样本：{' '.join(row.sample)}")
        entry: dict[str, Any] = audit.to_dict()
        entry["statuses"] = {
            row.factor: next((spec.status for spec in specs if spec.name == row.factor), "?")
            for row in audit.rows
        }
        if args.cost:
            entry["strict_window_cost"] = strict_window_cost(root, audit)
            print("—— 全窗口（min_periods=window）样本代价对照 ——")
            print(pd.DataFrame(entry["strict_window_cost"]).to_string(index=False))
        payload[trade_date.isoformat()] = entry
        if not audit.bars:
            print(f"！{trade_date} 没有日线分区，无法判定 bar 存在性")
            worst = max(worst, 2)
        elif audit.defects:
            worst = max(worst, 1)
        missing = [name for name in names if not factor_path(root, name, trade_date).is_file()]
        if missing:
            print(f"（{len(missing)} 个因子当日无分区，未纳入体检：{missing[:8]}）")

    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        print(f"体检结果已写入 {args.json}")
    if args.report_only:
        return 0
    return worst


if __name__ == "__main__":
    sys.exit(main())
