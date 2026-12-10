"""任务中心「社区舆情采集」执行器（kind=social_ingest）。

与 `scripts/ingest_social.py --task discover` 共用 `run_social_discover`，
每次 (platform, symbol, biz_date) 落一条尝试台账。任务执行不检查采集时间窗
（定时任务在 21:00 触发，本来就在默认窗口内；手动补跑不受窗口限制）。
空结果 `empty` 是正常答复，只有真实失败占比过半才把任务判为失败。

股票宇宙不再取股票池前 60 只，而是合并：复盘四个模板的相关个股
（涨停/炸板、龙虎榜、爆量、情绪复用涨停池）+ 自选/信号 + 两个平台的人气榜。
人气榜先采后用于选股，避免首跑时当天热榜还没入库。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from psycopg.connection import Connection

from quant.core.config import get_settings
from quant.data.social import PROVIDER_NAMES, build_providers
from quant.data.social.base import SHANGHAI, STOCK_RANK_BOARDS
from quant.data.social.holdings import extract_from_database
from quant.data.social.pool import collect_social_candidates, resolve_symbol_pool
from quant.data.social.runner import run_social_discover, run_social_stock_rank
from quant.data.social.score import score_authors
from quant.data.social.signals import compute_stock_signals
from quant.data.social.store import save_author_stocks
from quant.data.social.universe import DEFAULT_KEEP_DAYS, sync_social_universe
from quant.tasks.service import TaskService

_SYMBOL_LENGTH = 9


def normalize_social_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """参数全部可选：默认今天、配置平台、60 只股票池、每页 3 页、回看 3 天。"""
    raw_date = params.get("trade_date") or params.get("biz_date")
    try:
        trade_date = date.fromisoformat(str(raw_date)) if raw_date else date.today()
    except ValueError as exc:
        raise ValueError("trade_date 必须是 YYYY-MM-DD") from exc

    raw_platforms = params.get("platforms")
    if raw_platforms is None:
        platforms = list(get_settings().social_platforms or [])
    elif isinstance(raw_platforms, str):
        platforms = [item.strip().lower() for item in raw_platforms.split(",") if item.strip()]
    elif isinstance(raw_platforms, (list, tuple)):
        platforms = [str(item).strip().lower() for item in raw_platforms if str(item).strip()]
    else:
        raise ValueError("platforms 必须是字符串或字符串数组")
    platforms = list(dict.fromkeys(platforms))
    if not platforms:
        raise ValueError("platforms 不能为空；可先配置 QUANT_SOCIAL_PLATFORMS=taoguba")
    unknown = [name for name in platforms if name not in PROVIDER_NAMES]
    if unknown:
        raise ValueError(f"未知社区平台：{unknown}（可选 {sorted(PROVIDER_NAMES)}）")

    raw_symbols = params.get("symbols")
    if raw_symbols is None:
        symbols: list[str] = []
    elif isinstance(raw_symbols, str):
        symbols = [raw_symbols.strip().upper()]
    elif isinstance(raw_symbols, (list, tuple)):
        symbols = [str(item).strip().upper() for item in raw_symbols]
    else:
        raise ValueError("symbols 必须是代码字符串或代码数组")
    symbols = [symbol for symbol in dict.fromkeys(symbols) if symbol]
    for symbol in symbols:
        if (
            len(symbol) != _SYMBOL_LENGTH
            or symbol[6] != "."
            or not symbol[:6].isdigit()
            or symbol[7:] not in {"SH", "SZ", "BJ"}
        ):
            raise ValueError(f"非法股票代码：{symbol}")

    def _bounded_int(key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(params.get(key, default))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if not low <= value <= high:
            raise ValueError(f"{key} 必须在 {low}~{high} 之间")
        return value

    # 榜单是平台级公开数据，与「哪些平台做个股讨论采集」解耦：
    # 默认两个平台的榜单都采，否则只配了淘股吧讨论采集就永远拿不到同花顺热榜。
    raw_rank_platforms = params.get("rank_platforms")
    if raw_rank_platforms is None:
        rank_platforms = list(PROVIDER_NAMES)
    elif isinstance(raw_rank_platforms, str):
        rank_platforms = [
            item.strip().lower() for item in raw_rank_platforms.split(",") if item.strip()
        ]
    elif isinstance(raw_rank_platforms, (list, tuple)):
        rank_platforms = [
            str(item).strip().lower() for item in raw_rank_platforms if str(item).strip()
        ]
    else:
        raise ValueError("rank_platforms 必须是字符串或字符串数组")
    rank_platforms = list(dict.fromkeys(rank_platforms))
    if not rank_platforms:
        raise ValueError("rank_platforms 不能为空")
    unknown_rank = [name for name in rank_platforms if name not in PROVIDER_NAMES]
    if unknown_rank:
        raise ValueError(f"未知榜单平台：{unknown_rank}（可选 {sorted(PROVIDER_NAMES)}）")

    raw_boards = params.get("rank_boards")
    if raw_boards is None:
        rank_boards = sorted(
            {b for name in rank_platforms for b in STOCK_RANK_BOARDS.get(name, ())}
        )
    elif isinstance(raw_boards, str):
        rank_boards = [item.strip() for item in raw_boards.split(",") if item.strip()]
    elif isinstance(raw_boards, (list, tuple)):
        rank_boards = [str(item).strip() for item in raw_boards if str(item).strip()]
    else:
        raise ValueError("rank_boards 必须是字符串或字符串数组")
    allowed_boards = {b for name in rank_platforms for b in STOCK_RANK_BOARDS.get(name, ())}
    unknown_boards = [b for b in rank_boards if b not in allowed_boards]
    if unknown_boards:
        raise ValueError(f"未知榜单口径：{unknown_boards}（可选 {sorted(allowed_boards)}）")

    return {
        "trade_date": trade_date.isoformat(),
        "platforms": platforms,
        "rank_platforms": rank_platforms,
        "symbols": symbols,
        # 0 = 不限量：复盘相关个股 + 自选 + 热榜全量采集。
        "symbols_limit": _bounded_int("symbols_limit", 0, 0, 1000),
        "pages": _bounded_int("pages", 3, 1, 10),
        "lookback_days": _bounded_int("lookback_days", 3, 1, 30),
        # 持仓抽取单独看更长窗口：只回看 3 天时新信号都没有 5 日后续行情，胜率全是空。
        "stock_lookback_days": _bounded_int("stock_lookback_days", 30, 1, 365),
        "resume": bool(params.get("resume", True)),
        "dry_run": bool(params.get("dry_run", False)),
        "include_rank": bool(params.get("include_rank", True)),
        "rank_boards": rank_boards,
        "include_stocks": bool(params.get("include_stocks", True)),
        # 连续多少个交易日没被选股规则命中就移出采集宇宙。
        "universe_keep_days": _bounded_int("universe_keep_days", DEFAULT_KEEP_DAYS, 1, 60),
    }


def _resolve_trade_date(conn: Connection, day: date) -> date:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT max(cal_date) FROM trade_calendar WHERE is_open = true AND cal_date <= %s",
            (day,),
        )
        row = cur.fetchone()
    return row[0] if row and row[0] is not None else day


def execute_social_ingest(
    *,
    task_service: TaskService,
    task_id: int,
    connect_fn: Callable[[], Connection],
    params: Mapping[str, Any],
) -> None:
    try:
        normalized = normalize_social_params(params)
        settings = get_settings()
        providers = build_providers(settings, names=normalized["platforms"])
        if not providers:
            raise ValueError(f"平台 {normalized['platforms']} 全部不可用（或未配置）")

        conn = connect_fn()
        try:
            trade_date = _resolve_trade_date(conn, date.fromisoformat(normalized["trade_date"]))
            data_dir = Path(settings.data_dir)
            # 热榜先采：当天人气榜是选股来源之一，采完再合并宇宙才能覆盖新上榜个股。
            rank_report = None
            if normalized["include_rank"] and normalized["rank_boards"]:
                rank_providers = build_providers(settings, names=normalized["rank_platforms"])
                rank_report = run_social_stock_rank(
                    conn,
                    rank_providers,
                    rank_date=trade_date,
                    boards=normalized["rank_boards"],
                    dry_run=normalized["dry_run"],
                )
            symbols = normalized["symbols"]
            universe_report = None
            if not symbols:
                candidates = collect_social_candidates(
                    conn,
                    trade_date,
                    data_dir=data_dir,
                    rank_platforms=normalized["rank_platforms"],
                )
                universe_report = sync_social_universe(
                    conn,
                    trade_date,
                    candidates,
                    keep_days=normalized["universe_keep_days"],
                    dry_run=normalized["dry_run"],
                )
                symbols = universe_report.pop("symbols")
                if normalized["symbols_limit"]:
                    symbols = symbols[: normalized["symbols_limit"]]
            if not symbols:
                # 复盘/热榜/自选都为空时退回成交额池，避免任务空跑。
                symbols = resolve_symbol_pool(conn, trade_date, limit=60, data_dir=data_dir)
            task_service.progress(
                task_id,
                0,
                total=max(1, len(symbols)),
                message=f"开始采集：{len(symbols)} 只 / {'+'.join(normalized['platforms'])}",
            )

            def _on_progress(done: int, total: int) -> None:
                task_service.progress(task_id, done, total=total)

            report = run_social_discover(
                conn,
                providers,
                biz_date=trade_date,
                symbols=symbols,
                pages=normalized["pages"],
                lookback_days=normalized["lookback_days"],
                batch=f"social_{trade_date.isoformat()}",
                resume=normalized["resume"],
                dry_run=normalized["dry_run"],
                progress=_on_progress,
            )
            stock_hits = 0
            if normalized["include_stocks"] and not normalized["dry_run"]:
                since = datetime.combine(trade_date, time.min, tzinfo=SHANGHAI) - timedelta(
                    days=max(1, normalized["stock_lookback_days"])
                )
                until = datetime.combine(trade_date + timedelta(days=1), time.min, tzinfo=SHANGHAI)
                stock_hits = save_author_stocks(
                    conn, extract_from_database(conn, since=since, until=until)
                )
            # 评分是纯库内计算（秒级），跟着日任务跑才不会出现「好几天前才评过」的榜单。
            score_rows = 0
            if not normalized["dry_run"]:
                # 人气榜平台也参与评分：否则只采淘股吧时同花顺博主榜会一直停在旧日期。
                for name in dict.fromkeys(
                    [*normalized["platforms"], *normalized["rank_platforms"]]
                ):
                    score_rows += len(score_authors(conn, score_date=trade_date, platform=name))
            # 信号在评分之后聚合：作者评分权重直接进热度公式。
            signal_report = None
            if not normalized["dry_run"]:
                signal_report = compute_stock_signals(conn, trade_date=trade_date)
                conn.commit()
        finally:
            conn.close()

        detail = report.to_dict()
        payload = {**normalized, "report": detail}
        payload["stock_hits"] = stock_hits
        if signal_report is not None:
            payload["signal_report"] = signal_report
        if universe_report is not None:
            payload["universe_report"] = universe_report
        if rank_report is not None:
            payload["rank_report"] = rank_report.to_dict()
        evaluated = report.ok + report.empty + report.failed
        failed_ratio = report.failed / evaluated if evaluated else 0.0
        summary = (
            f"采集 {report.biz_date}：{report.symbols} 只，ok {report.ok} / empty {report.empty} "
            f"/ failed {report.failed} / blocked {report.blocked}，新入库 {report.inserted}"
            f"，评论 {report.comments}、话题 {report.topics}"
        )
        summary += f"；作者个股信号 {stock_hits} 条"
        summary += f"；博主评分 {score_rows} 位"
        if signal_report is not None:
            summary += (
                f"；热度信号 {signal_report['symbols']} 只（异动 {len(signal_report['surges'])}）"
            )
        if universe_report is not None:
            summary += (
                f"；宇宙候选 {universe_report['selected']} 只、保留 "
                f"{universe_report['retained']} 只、移除 {universe_report['removed']} 只"
            )
        if rank_report is not None:
            summary += (
                f"，人气榜 {rank_report.ok}/{rank_report.boards} 成功，入库 {rank_report.rows} 行"
            )
        task_service.progress(task_id, len(symbols), total=max(1, len(symbols)), message=summary)
        if failed_ratio > 0.5:
            task_service.fail(task_id, f"{summary}；真实失败占比 {failed_ratio:.0%}", payload)
        else:
            task_service.succeed(task_id, payload)
    except Exception as exc:  # noqa: BLE001 - 后台任务异常写入统一终态
        task_service.fail(task_id, f"{type(exc).__name__}: {exc}", {})
