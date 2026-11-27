"""源侧覆盖探针：先量「这个源到底覆不覆盖这个交易所」，再决定落什么证据（票 59 验收 6）。

为什么要有这个脚本：北交所之于 baostock 是「接口直接报 10004011 股票代码未标识sh或sz」，
不是「查了没有分红」。两者在库里必须长成不同的东西——前者是源侧盲区（`not_covered` 尝试 /
`source_not_covered` 裁决），后者才是「双源一致确认无事件」。把前者写成后者，等于用一次
接口不返回给全市场的分红史下结论。

探针**绕过**入库脚本的 `_out_of_scope` 短路（那是结论，不是证据），逐只真调适配器，
每条结论都带原始错误码或返回行数：

  .venv/bin/python -m scripts.probe_source_coverage --exchange BJ --sample 12
  .venv/bin/python -m scripts.probe_source_coverage --exchange BJ --sample 12 --write
  .venv/bin/python -m scripts.probe_source_coverage --exchange BJ --symbols 920000.BJ --write

退出码：0=每个源都有明确判定（覆盖或不覆盖）；1=有源判不出来（卡死/未知错误），得重探。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from psycopg.connection import Connection

from quant.core.db import get_conn
from quant.core.logger import logger, setup_logger
from quant.core.version import code_version
from quant.data.events import (
    ATTEMPT_BANNED,
    ATTEMPT_FAILED,
    ATTEMPT_NOT_COVERED,
    ATTEMPT_OK,
    RULING_SOURCE_NOT_COVERED,
    EventAttempt,
    EventRuling,
    record_attempts,
    store_ruling,
)
from quant.data.ingestion.akshare_adapter import AkShareAdapter
from quant.data.ingestion.baostock_adapter import BaostockAdapter
from quant.data.ingestion.base import SourceBanned, StalledFetch, fetch_budget

SOURCES = ("akshare", "baostock")
# baostock 的非 SH/SZ 代码在查询层就被拒：错误码就是「这个源不覆盖这个交易所」的证据
_NOT_COVERED_HINTS = ("未标识sh或sz", "10004011", "代码格式")


@dataclass(frozen=True)
class ProbeResult:
    """一次 标的 × 源 的探针结论。"""

    symbol: str
    source: str
    verdict: str
    rows: int
    evidence: str
    duration_ms: int

    def to_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "source": self.source,
            "verdict": self.verdict,
            "rows": self.rows,
            "evidence": self.evidence,
            "duration_ms": self.duration_ms,
        }


def _classify(source: str, result: ProbeResult) -> str:
    """探针结论 → 尝试台账状态。"""
    if result.verdict == "covered":
        return ATTEMPT_OK
    if result.verdict == "not_covered":
        return ATTEMPT_NOT_COVERED
    if result.verdict == "banned":
        return ATTEMPT_BANNED
    return ATTEMPT_FAILED


def probe_symbol(
    symbol: str,
    source: str,
    fetch,
    *,
    start: date,
    end: date,
    budget: int,
) -> ProbeResult:
    """真调一次该源的事件接口，按返回/报错形态判定覆盖，卡死由 `fetch_budget` 打断。"""
    began = time.monotonic()

    def _done(verdict: str, rows: int, evidence: str) -> ProbeResult:
        return ProbeResult(
            symbol=symbol,
            source=source,
            verdict=verdict,
            rows=rows,
            evidence=evidence,
            duration_ms=int((time.monotonic() - began) * 1000),
        )

    try:
        with fetch_budget(budget):
            frame = fetch(symbol, start, end)
    except SourceBanned as exc:
        return _done("banned", 0, f"{type(exc).__name__}: {exc}")
    except StalledFetch as exc:
        return _done("stalled", 0, f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 - 错误码就是判据，这里必须按文本分类而不是枚举异常
        text = f"{type(exc).__name__}: {exc}"
        if any(hint in text for hint in _NOT_COVERED_HINTS):
            return _done("not_covered", 0, text)
        return _done("error", 0, text)
    rows = 0 if frame is None else len(frame)
    return _done("covered", rows, f"返回 {rows} 行")


def run_probe(
    symbols: list[str],
    *,
    start: date,
    end: date,
    budget: int,
    sources: tuple[str, ...] = SOURCES,
) -> list[ProbeResult]:
    adapters = {"akshare": AkShareAdapter(), "baostock": BaostockAdapter()}
    results: list[ProbeResult] = []
    try:
        for symbol in symbols:
            for source in sources:
                result = probe_symbol(
                    symbol,
                    source,
                    adapters[source].fetch_events,
                    start=start,
                    end=end,
                    budget=budget,
                )
                results.append(result)
                logger.info(
                    "{} × {} → {}（{} 行，{}，{} 毫秒）",
                    symbol,
                    source,
                    result.verdict,
                    result.rows,
                    result.evidence,
                    result.duration_ms,
                )
                if result.verdict == "stalled":
                    # 卡死说明这条 socket 已经不可信，换下一只票前先作废会话
                    logout = getattr(adapters[source], "logout", None)
                    if logout is not None:
                        logout()
    finally:
        for adapter in adapters.values():
            logout = getattr(adapter, "logout", None)
            if logout is not None:
                logout()
    return results


def summarize_probe(results: list[ProbeResult], *, exchange: str) -> dict[str, object]:
    """每个源一个判定：覆盖 = 有任意一只返回过行；不覆盖 = 每一只都被接口拒绝。"""
    per_source: dict[str, dict[str, object]] = {}
    for source in dict.fromkeys(result.source for result in results):
        items = [result for result in results if result.source == source]
        verdicts = {result.verdict for result in items}
        if "covered" in verdicts:
            call = "覆盖"
        elif verdicts == {"not_covered"}:
            call = "不覆盖"
        else:
            call = "判不出来"
        per_source[source] = {
            "call": call,
            "probed": len(items),
            "symbols_with_rows": sum(1 for item in items if item.rows > 0),
            "total_rows": sum(item.rows for item in items),
            "verdicts": {
                verdict: sum(1 for item in items if item.verdict == verdict)
                for verdict in sorted(verdicts)
            },
            "evidence": [item.evidence for item in items if item.evidence][:3],
        }
    return {
        "code_version": code_version(),
        "exchange": exchange,
        "window": None,
        "symbols": len({result.symbol for result in results}),
        "per_source": per_source,
        "undecided": sorted(
            source for source, info in per_source.items() if info["call"] == "判不出来"
        ),
    }


def persist(
    conn: Connection,
    results: list[ProbeResult],
    *,
    batch: str,
    start: date,
    end: date,
    rule_blind_spots: bool,
) -> dict[str, int]:
    """把探针结论落成证据：逐源 `not_covered` 尝试 + （仅当所有源都不覆盖时）盲区裁决。"""
    counts = {"attempts": 0, "rulings": 0}
    attempts = [
        EventAttempt(
            symbol=result.symbol,
            source=result.source,
            status=_classify(result.source, result),
            start_date=start,
            end_date=end,
            event_rows=result.rows,
            duration_ms=result.duration_ms,
            error=result.evidence,
            batch=batch,
            code_version=code_version(),
        )
        for result in results
    ]
    # `with conn:` 在 psycopg3 里会在退出时 close()（非池连接），调用方拿到的连接就此作废——
    # 这里只要提交，不要关。
    record_attempts(conn, attempts)
    counts["attempts"] = len(attempts)
    if rule_blind_spots:
        # 只有「所有被查的源都不覆盖这只标的」才够格写裁决；单源不覆盖由尝试台账说明
        for symbol in dict.fromkeys(result.symbol for result in results):
            items = [result for result in results if result.symbol == symbol]
            if all(item.verdict == "not_covered" for item in items):
                store_ruling(
                    conn,
                    EventRuling(
                        symbol=symbol,
                        reason="源侧覆盖探针判定：全部供应商接口都不覆盖该标的",
                        action=RULING_SOURCE_NOT_COVERED,
                        evidence=f"probe_source_coverage batch={batch}",
                    ),
                )
                counts["rulings"] += 1
    conn.commit()
    return counts


def _spread(pool: list[str], size: int) -> list[str]:
    """等距取 size 只：覆盖整个代码段，且同一宇宙每次抽到同一批（可复现）。"""
    if size <= 0 or len(pool) <= size:
        return list(pool)
    step = len(pool) / size
    return [pool[int(index * step)] for index in range(size)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exchange", choices=["SH", "SZ", "BJ"], default="BJ")
    parser.add_argument(
        "--symbols", nargs="*", default=None, help="指定标的（默认从 stock 表抽样）"
    )
    parser.add_argument("--sample", type=int, default=12, help="抽样只数")
    # 窗口与回补默认一致：尝试台账的行要说明「这个源在这个窗口答过话」，
    # 窗口不同会被读成两次不同的覆盖
    parser.add_argument("--start", type=date.fromisoformat, default=date(2007, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date.today())
    parser.add_argument("--budget-seconds", type=int, default=60)
    parser.add_argument("--write", action="store_true", help="结论落尝试台账")
    parser.add_argument(
        "--rule-blind-spots", action="store_true", help="全源不覆盖的标的落 source_not_covered 裁决"
    )
    parser.add_argument("--json", type=Path, default=None, help="探针报告输出路径")
    args = parser.parse_args(argv)
    setup_logger()

    if args.symbols:
        pool = list(args.symbols)
    else:
        # 等距抽样而非取前 N 只：BJ 的 43xxxx/83xxxx/87xxxx/920xxx 是四代代码，
        # 按 symbol 排序取前 12 只只会探到最老的一代，判出的「覆盖/不覆盖」代表不了全体。
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT symbol FROM stock WHERE exchange = %s ORDER BY symbol",
                (args.exchange,),
            )
            pool = [str(row[0]) for row in cur.fetchall()]
    symbols = _spread(pool, args.sample) if not args.symbols else pool
    if not symbols:
        logger.error("抽样为空：交易所 {} 在 stock 表里没有标的", args.exchange)
        return 1
    logger.info(
        "探针：{} 交易所 {} 只（池 {} 只）× 源 {}",
        args.exchange,
        len(symbols),
        len(pool),
        list(SOURCES),
    )
    # 探针阶段不握着数据库连接：十几只票的抓取能跑到几分钟，空闲连接在此期间没有任何用处
    results = run_probe(
        symbols,
        start=args.start,
        end=args.end,
        budget=args.budget_seconds,
    )
    report = summarize_probe(results, exchange=args.exchange)
    report["window"] = [args.start.isoformat(), args.end.isoformat()]
    # 抽样基准落进报告：别人复核「不覆盖」这个结论时，得知道它是从多大池子里取几只探的
    report["sampling"] = {"pool": len(pool), "sampled": symbols}
    report["results"] = [result.to_dict() for result in results]

    with get_conn() as conn:
        if args.write:
            report["persisted"] = persist(
                conn,
                results,
                batch=f"probe_{args.exchange}",
                start=args.start,
                end=args.end,
                rule_blind_spots=args.rule_blind_spots,
            )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM corporate_event WHERE symbol IN "
                "(SELECT symbol FROM stock WHERE exchange = %s)",
                (args.exchange,),
            )
            coverage = int(cur.fetchone()[0])
        report[f"{args.exchange}_effective_event_rows"] = coverage

    for source, info in report["per_source"].items():
        logger.info(
            "{} 对 {}：{}（探针 {} 只，返回过行的 {} 只，共 {} 行；形态 {}）",
            source,
            args.exchange,
            info["call"],
            info["probed"],
            info["symbols_with_rows"],
            info["total_rows"],
            info["verdicts"],
        )
        for line in info["evidence"]:
            logger.info("    证据：{}", line)
    logger.info(
        "{} 交易所生效事件行数（stock ∩ corporate_event）：{}",
        args.exchange,
        coverage,
    )
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("报告已写入 {}", args.json)
    if report["undecided"]:
        logger.error(
            "判不出来的源：{} —— 卡死或未知错误，结论不落库，重探后再写", report["undecided"]
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
