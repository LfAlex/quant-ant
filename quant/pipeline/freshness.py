"""数据新鲜度检查：收盘后 1 小时核对当日日线/因子/榜单是否已更新。

- 日线：Parquet 年分区中覆盖 trade_date 的标的占比 ≥ 阈值。
- 因子：全部 active 因子都有 `date=<trade_date>.parquet`。
- 榜单：全部 active 策略在 strategy_signal 均有当日记录。
- 幽灵值：量价类因子「当日有值但当日无 bar」的标的数为 0（票 54）。
- 事件族：按源 `max(ex_date)` 落后交易日数、双源分歧数（离线体检按 qfq 断点影响分级）、
  零事件标的按抓取台账三分类（票 58/59）；
  「除息形态下跌日 vs 台账事件」只报告不卡（假阳性实测 4,917:70）。
  其中会卡人的三项由 `run_event_gate` 挂进日终主链路的 cross_check 步。
- 未通过时通过 notify 接口告警；是否到收盘后 1 小时由 freshness_window_open 判定。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd
from psycopg.connection import Connection

from quant.core.db import require_row
from quant.core.jsonutil import jsonable
from quant.core.logger import logger
from quant.core.numeric import numeric_series
from quant.data.events import (
    COVERAGE_BLIND_SPOT,
    COVERAGE_CONFIRMED_NONE,
    COVERAGE_HAS_EVENTS,
    COVERAGE_NEVER_ATTEMPTED,
    COVERAGE_RULED_NONE,
    COVERAGE_SINGLE_SOURCE,
    COVERAGE_UNCONFIRMED,
    IMPACT_BLOCKING_RATIO,
    TIER_HIGH,
    TIER_LOW,
    VENDOR_SOURCES,
    EventConflict,
    classify_coverage,
    conflict_impact,
    conflict_tier,
    list_conflicts,
)
from quant.data.news.gate import GATE_PASS, news_freshness
from quant.data.store import last_close_before
from quant.factor.diagnostics import phantom_values
from quant.factor.storage import factor_path

CLOSE_TIME = time(15, 0)
DEFAULT_DELAY = timedelta(hours=1)
DEFAULT_COVERAGE = 0.9


class Notifier(Protocol):
    def send(self, webhook: str, text: str) -> bool: ...


@dataclass(frozen=True)
class FreshnessCheck:
    """单项新鲜度结果。"""

    name: str
    ok: bool
    detail: str
    latest: str | None = None
    expected: str | None = None
    coverage: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "name": self.name,
                "ok": self.ok,
                "detail": self.detail,
                "latest": self.latest,
                "expected": self.expected,
                "coverage": self.coverage,
            }
        )


@dataclass
class FreshnessReport:
    """一次新鲜度检查的汇总。"""

    trade_date: date
    checked_at: datetime
    checks: list[FreshnessCheck] = field(default_factory=list)
    window_open: bool = False
    alerted: bool = False

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks)

    @property
    def failures(self) -> list[str]:
        return [check.name for check in self.checks if not check.ok]

    def to_dict(self) -> dict[str, Any]:
        return jsonable(
            {
                "trade_date": self.trade_date,
                "checked_at": self.checked_at,
                "status": "ok" if self.ok else "fail",
                "window_open": self.window_open,
                "alerted": self.alerted,
                "failures": self.failures,
                "checks": [check.to_dict() for check in self.checks],
            }
        )


def freshness_window_open(
    trade_date: date,
    now: datetime,
    *,
    close: time = CLOSE_TIME,
    delay: timedelta = DEFAULT_DELAY,
) -> bool:
    """收盘 + delay 之后才执行告警（历史日期视为已到窗口）。"""
    deadline = datetime.combine(trade_date, close) + delay
    return now >= deadline


def check_daily(
    data_dir: Path | str,
    trade_date: date,
    *,
    coverage_threshold: float = DEFAULT_COVERAGE,
    max_files: int | None = None,
) -> FreshnessCheck:
    """日线：当日 Parquet 覆盖标的占比。"""
    root = Path(data_dir) / "daily" / f"year={trade_date.year}"
    files = sorted(root.glob("symbol=*.parquet"))
    if max_files is not None and max_files > 0:
        files = files[:max_files]
    total = len(files)
    if total == 0:
        return FreshnessCheck(
            name="daily",
            ok=False,
            detail=f"无日线分区 {root}",
            expected=trade_date.isoformat(),
        )

    hit = 0
    latest: date | None = None
    for path in files:
        try:
            frame = pd.read_parquet(path, columns=["date"])
        except Exception as exc:  # noqa: BLE001 - 单文件损坏计入未更新
            logger.warning("日线文件 {} 读取失败：{}", path, exc)
            continue
        if frame.empty:
            continue
        dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
        if dates.empty:
            continue
        file_latest = dates.max().date()
        if latest is None or file_latest > latest:
            latest = file_latest
        if (dates.dt.date == trade_date).any():
            hit += 1

    coverage = hit / total
    ok = hit > 0 and coverage >= coverage_threshold and latest is not None and latest >= trade_date
    detail = f"当日覆盖 {hit}/{total}（{coverage:.1%}），最新 {latest or '-'}"
    return FreshnessCheck(
        name="daily",
        ok=ok,
        detail=detail,
        latest=latest.isoformat() if latest else None,
        expected=trade_date.isoformat(),
        coverage=coverage,
    )


def factor_history(
    data_dir: Path | str,
    factor_names: Sequence[str],
) -> dict[str, tuple[date, date, int]]:
    """每个因子的值分区跨度：(首日, 末日, 交易日数)；无分区的因子不出现。

    「当日有文件」只说明今天算出来了，看不出历史厚度——回测与策略打分要的是
    连续区间，只有天数能暴露「刚注册、从未回补」这类静默缺口。
    """
    root = Path(data_dir) / "factors"
    out: dict[str, tuple[date, date, int]] = {}
    for name in dict.fromkeys(factor_names):
        folder = root / name
        if not folder.is_dir():
            continue
        days = sorted(
            date.fromisoformat(path.name[len("date=") : -len(".parquet")])
            for path in folder.glob("date=*.parquet")
        )
        if days:
            out[name] = (days[0], days[-1], len(days))
    return out


def check_factors(
    data_dir: Path | str,
    trade_date: date,
    factor_names: Sequence[str],
    *,
    min_history_days: int = 0,
    thickness_exempt: Sequence[str] = (),
) -> FreshnessCheck:
    """因子：全部目标因子都有当日分区文件；可选要求最小历史厚度。

    `thickness_exempt` 里的因子（注册表标注 `coverage_class=structural`）豁免厚度门禁：
    它们的分区数由上游快照保留期决定，重算补不回来，天天告警只会淹没真问题。
    当日缺分区仍然算失败——上游今天没落数是要人管的。
    """
    names = list(dict.fromkeys(factor_names))
    if not names:
        return FreshnessCheck(name="factors", ok=True, detail="无 active 因子")
    missing = [
        name for name in names if not factor_path(Path(data_dir), name, trade_date).is_file()
    ]
    exempt = {str(name) for name in thickness_exempt}
    histories = factor_history(data_dir, names)
    ordered = sorted((days, name) for name, (_, _, days) in histories.items())
    thin = [
        item
        for item in ordered
        if min_history_days > 0 and item[0] < min_history_days and item[1] not in exempt
    ]
    waived = [
        item
        for item in ordered
        if min_history_days > 0 and item[0] < min_history_days and item[1] in exempt
    ]
    detail = (
        f"{len(names)} 个因子当日齐备"
        if not missing
        else f"缺 {len(missing)}/{len(names)}：{', '.join(missing[:10])}"
    )
    if ordered:
        thinnest = "、".join(f"{name} {days} 天" for days, name in ordered[:3])
        detail += f"（历史最薄：{thinnest}）"
    if thin:
        detail += f"；历史 <{min_history_days} 天的有 {len(thin)} 个"
    if waived:
        detail += f"；结构性上限豁免 {len(waived)} 个：{', '.join(name for _, name in waived[:8])}"
    return FreshnessCheck(
        name="factors",
        ok=not missing and not thin,
        detail=detail,
        expected=trade_date.isoformat(),
        coverage=(len(names) - len(missing)) / len(names),
    )


def check_factor_phantoms(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
) -> FreshnessCheck:
    """幽灵值：量价类因子「当日有值但当日无 bar」的标的必须为 0（票 54）。

    基本面/另类类的同类计数只出现在 detail 里做对照——财报 carry-forward 是设计语义，
    拿它告警会把真问题淹掉。
    """
    categories = _active_factor_categories(conn)
    if not categories:
        return FreshnessCheck(name="phantoms", ok=True, detail="无 active 因子")
    try:
        audit = phantom_values(data_dir, trade_date, categories=categories)
    except Exception as exc:  # noqa: BLE001 - 判据自身失败要报出来，不能当作通过
        logger.error("幽灵值体检失败：{}", exc)
        return FreshnessCheck(
            name="phantoms",
            ok=False,
            detail=f"无法判定（体检自身失败：{type(exc).__name__}: {exc}）",
            expected=trade_date.isoformat(),
        )
    if not audit.bars:
        return FreshnessCheck(
            name="phantoms",
            ok=False,
            detail=f"{trade_date} 没有日线分区，无法判定 bar 存在性（未验证不等于通过）",
            expected=trade_date.isoformat(),
        )
    defects = audit.defects
    listed = "、".join(f"{row.factor}[{row.phantom} 只/{row.ratio:.4%}]" for row in defects[:5])
    if defects:
        detail = (
            f"{len(defects)} 个量价因子当日有幽灵值（有值但当日无 bar）：{listed}"
            f"｜当日有 bar {audit.bars} 只"
        )
    else:
        tech_total = sum(1 for row in audit.rows if row.defect)
        detail = f"{tech_total} 个量价因子当日幽灵值为 0｜当日有 bar {audit.bars} 只"
    reported = audit.reported
    if reported:
        note = "、".join(f"{row.factor}[{row.phantom}]" for row in reported[:5])
        detail += f"；非量价类同日计数（只报告，不判缺陷）：{note}"
    return FreshnessCheck(
        name="phantoms",
        ok=not defects,
        detail=detail,
        expected=trade_date.isoformat(),
    )


DEFAULT_EVENT_LAG_DAYS = 20
DEFAULT_MAX_EVENT_CONFLICTS = 0
DEFAULT_MAX_ZERO_EVENT_SYMBOLS = 0
DEFAULT_EVENT_GAP_LOOKBACK = 10
MIN_GAP_AMOUNT = 0.01
MAX_GAP_RATIO = 0.10


def _trading_days_between(conn: Connection, lo: date, hi: date) -> int | None:
    """(lo, hi] 的开市日数；日历没覆盖到 hi 时返回 None——判不了不能算作「落后 0 天」。"""
    if hi <= lo:
        return 0
    with conn.cursor() as cur:
        cur.execute("SELECT max(cal_date) FROM trade_calendar WHERE is_open = true")
        top = require_row(cur.fetchone())[0]
        if top is None or _as_date(top) < hi:
            return None
        cur.execute(
            "SELECT count(*) FROM trade_calendar "
            "WHERE is_open = true AND cal_date > %s AND cal_date <= %s",
            (lo, hi),
        )
        return int(require_row(cur.fetchone())[0])


def _as_date(value: Any) -> date:
    return value.date() if isinstance(value, datetime) else value


def check_event_source_lag(
    conn: Connection,
    trade_date: date,
    *,
    max_lag_days: int = DEFAULT_EVENT_LAG_DAYS,
) -> FreshnessCheck:
    """事件新鲜度：按供应商源看 `max(ex_date)` 落后多少个交易日（票 58 验收 3）。

    只算供应商源：人工裁决行的除息日必然是历史某天，把它当成「一个落后的源」是误报。
    单源落后**报出来但不卡**，卡的是「全部在档源都落后」「台账缺源」「日历判不了」——
    落后的数字永远写在 detail 里，看得见不等于每天都要报警。
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT source, max(ex_date), count(*) "
            "FROM corporate_event_source WHERE source = ANY(%s) "
            "GROUP BY source ORDER BY source",
            (list(VENDOR_SOURCES),),
        )
        rows = [(str(row[0]), row[1], int(row[2])) for row in cur.fetchall()]
    if not rows:
        return FreshnessCheck(
            name="events_lag",
            ok=False,
            detail=(
                "corporate_event_source 台账为空，无法按源判定事件新鲜度"
                "（未验证不等于通过；票 58 前只有 corporate_event 生效值）"
            ),
            expected=trade_date.isoformat(),
        )
    parts: list[str] = []
    stale: list[str] = []
    unknown: list[str] = []
    latest: date | None = None
    for source, last_ex, count in rows:
        if last_ex is None:
            unknown.append(source)
            parts.append(f"{source}[台账 {count} 行，无 ex_date]")
            continue
        day = _as_date(last_ex)
        latest = day if latest is None or day > latest else latest
        lag = _trading_days_between(conn, day, trade_date)
        parts.append(f"{source}[{day.isoformat()} 落后 {lag if lag is not None else '?'} 交易日]")
        if lag is None:
            unknown.append(source)
        elif lag > max_lag_days:
            stale.append(f"{source}（落后 {lag}）")
    detail = f"阈值 {max_lag_days} 个交易日｜" + "、".join(parts)
    missing = [src for src in VENDOR_SOURCES if src not in {row[0] for row in rows}]
    if stale:
        detail += f"；{len(stale)} 个源落后：{'、'.join(stale)}"
    if len(stale) == len(rows):
        detail += "｜全部在档源都落后 ⇒ 事件台账整体不新鲜，最近一轮分红可能整段缺失"
    else:
        detail += (
            "｜仍有源在阈值内，不卡：两家分红表发布节奏本就不同"
            "（实测 baostock 结构性滞后 akshare 约一个月），"
            "卡单源会让日链天天为正常现象报警，把真问题淹掉"
        )
    if missing:
        detail += f"；台账缺源 {'、'.join(missing)}（对账只剩一只眼睛）"
    if unknown:
        detail += f"；{len(unknown)} 个源无法判定（交易日历未覆盖）：{'、'.join(unknown)}"
    return FreshnessCheck(
        name="events_lag",
        ok=not unknown and not missing and len(stale) < len(rows),
        detail=detail,
        latest=latest.isoformat() if latest else None,
        expected=trade_date.isoformat(),
        coverage=None,
    )


def check_event_conflicts(
    conn: Connection,
    *,
    max_conflicts: int = DEFAULT_MAX_EVENT_CONFLICTS,
    symbols: Sequence[str] | None = None,
    data_dir: Path | str | None = None,
    impact_threshold: float = IMPACT_BLOCKING_RATIO,
) -> FreshnessCheck:
    """双源分歧：从台账重算，按**影响**分级后才决定卡不卡（票 58 验收 2 + 票 59 验收 5）。

    分歧只能是待裁决项，不能是静默覆盖。已裁决（生效值来自 `corporate_event_ruling`）的分歧
    不再阻塞：显式结案的记录留在清单里可查，但用「一直报错」表达「已经处理完」只会把下一个
    真问题淹掉。

    票 59 加的第二级：全市场跑完后分歧条数会到几百，逐条人肉裁决不现实。给了 `data_dir` 就按
    「断点占前收盘的比例」分级，≥ 阈值的（能造成 >1% qfq 断点）继续卡并要求第三源，
    不足阈值的报数不卡。**没给 `data_dir` 或读不到前收盘价就全部照卡**——判不出影响不等于影响小。
    """
    scoped = f"{len(symbols)} 只标的" if symbols else "全市场"
    all_conflicts = list_conflicts(
        conn,
        symbols=list(symbols) if symbols else None,
        include_adjudicated=True,
    )
    conflicts = [item for item in all_conflicts if not item.adjudicated]
    ruled = [item for item in all_conflicts if item.adjudicated]
    tail = f"；另有 {len(ruled)} 条已裁决分歧（留档不阻塞）" if ruled else ""
    if not conflicts:
        return FreshnessCheck(
            name="events_conflicts",
            ok=True,
            detail=f"{scoped}双源分歧 0 条（台账与生效值同源可复现）{tail}",
        )
    root = Path(data_dir) if data_dir is not None else None
    cache: dict[str, pd.DataFrame | None] = {}
    graded: list[tuple[EventConflict, float | None]] = []
    for item in conflicts:
        close = last_close_before(root, item.symbol, item.ex_date, cache) if root else None
        graded.append((item, conflict_impact(item, close) if root else None))
    blocking = [pair for pair in graded if conflict_tier(pair[1], impact_threshold) == TIER_HIGH]
    visible = [pair for pair in graded if conflict_tier(pair[1], impact_threshold) == TIER_LOW]
    by_symbol = {item.symbol for item, _impact in blocking}
    listed = "；".join(
        f"{item.symbol} {item.ex_date.isoformat()} {item.event_type}.{item.field}="
        + "/".join(f"{src or '?'}={val}" for src, val in sorted(item.observed.items()))
        + (f"（断点 {impact:.2%}）" if impact is not None else "（影响判不出来）")
        for item, impact in blocking[:5]
    )
    graded_note = (
        f"按影响分级（阈值 {impact_threshold:.0%} 前收盘）："
        f"需第三源裁决 {len(blocking)} 条、留档不阻塞 {len(visible)} 条；"
        if root is not None
        else ""
    )
    return FreshnessCheck(
        name="events_conflicts",
        ok=len(blocking) <= max_conflicts,
        detail=(
            f"{len(conflicts)} 条分歧、涉及 {len({item.symbol for item in conflicts})} 只标的；"
            f"{graded_note}"
            f"阻塞 {len(blocking)} 条涉及 {len(by_symbol)} 只（阈值 {max_conflicts}）："
            f"{listed}{'…' if len(blocking) > 5 else ''}"
            "｜生效值按源优先级取值，与写入顺序无关，但分歧必须显式裁决"
        ),
    )


def check_event_symbol_coverage(
    conn: Connection,
    symbols: Sequence[str],
    *,
    max_zero: int = DEFAULT_MAX_ZERO_EVENT_SYMBOLS,
) -> FreshnessCheck:
    """按**抓取尝试台账**给宇宙分桶，只有「没确定答复」的标的才算未处理项（票 59 验收 1）。

    票 58 的版本直接看 `corporate_event` 行数判零事件：在 362 只上是「4 只需要人工裁决」，
    放到 5,250 只上就是「5,250 只需要人工裁决」——门禁在市场规模下失效而不是变严。
    现在把零事件拆成：双源一致确认无事件 / 单源确认（另一源缺席原因在案）/ 人工裁决确认 /
    已知盲区（源不覆盖，如北交所之于 baostock）/ 未抓或全失败（唯一待办）。
    """
    universe = [str(item) for item in dict.fromkeys(symbols)]
    if not universe:
        return FreshnessCheck(
            name="events_coverage",
            ok=False,
            detail=(
                "没有可用的成分宇宙（data/snapshots 缺 CSI300 快照），"
                "事件覆盖率无法判定（未验证不等于通过）"
            ),
        )
    audit = classify_coverage(conn, universe)
    has_events = audit.count(COVERAGE_HAS_EVENTS)
    pending = audit.pending
    coverage = has_events / len(universe)
    confirmed = audit.count(COVERAGE_CONFIRMED_NONE)
    # 「只有一个源适用」的确认要单列：北交所的 baostock 盲区若混进「双源一致」，
    # 读门禁的人会以为零事件有两层证据，而实际只有一层。
    single_applicable = audit.single_applicable_confirmed
    confirmed_label = f"确认无事件 {confirmed}"
    if single_applicable:
        by_source = "、".join(
            f"{source} 不覆盖 {len(items)} 只"
            for source, items in sorted(audit.out_of_scope_by_source.items())
        )
        confirmed_label += f"（其中 {single_applicable} 只仅一个源适用：{by_source}）"
    detail = (
        f"宇宙 {len(universe)} 只，有事件 {has_events} 只（{coverage:.1%}）；"
        f"零事件 {len(universe) - has_events} 只中："
        f"{confirmed_label}、"
        f"单源确认 {audit.count(COVERAGE_SINGLE_SOURCE)}、"
        f"已裁决「确认无事件」{audit.count(COVERAGE_RULED_NONE)}、"
        f"已知盲区 {audit.count(COVERAGE_BLIND_SPOT)}、"
        f"无确定答复 {len(pending)}"
    )
    if pending:
        listed = "、".join(pending[:10]) + ("…" if len(pending) > 10 else "")
        never = audit.count(COVERAGE_NEVER_ATTEMPTED)
        unconfirmed = audit.count(COVERAGE_UNCONFIRMED)
        detail += (
            f"；{len(pending)} 只未裁决/未确认（阈值 {max_zero}）：从未抓取 {never} 只、"
            f"抓过但所有源都没答上 {unconfirmed} 只，例 {listed}"
            "——不接受「没数据当没事件」，需补抓或显式裁决为「确认不分红」"
        )
    return FreshnessCheck(
        name="events_coverage",
        ok=len(pending) <= max_zero,
        detail=detail,
        coverage=coverage,
    )


@dataclass(frozen=True)
class GapAudit:
    """「除息形态缺口 vs 台账事件」计数。"""

    window: tuple[date, date] | None
    symbols: int
    gaps: int
    backed: int

    @property
    def unbacked(self) -> int:
        return self.gaps - self.backed


def _bars_window(
    data_dir: Path,
    symbol: str,
    start: date,
    end: date,
) -> pd.DataFrame:
    frames = []
    for year in range(start.year, end.year + 1):
        path = data_dir / "daily" / f"year={year}" / f"symbol={symbol}.parquet"
        if not path.exists():
            continue
        try:
            frame = pd.read_parquet(path, columns=["date", "close"])
        except Exception as exc:  # noqa: BLE001 - 单文件损坏跳过，不误判成缺口
            logger.warning("日线 {} 读取失败：{}", path, exc)
            continue
        day = pd.to_datetime(frame["date"], errors="coerce").dt.date
        frames.append(frame.assign(day=day).loc[(day >= start) & (day <= end)])
    if not frames:
        return pd.DataFrame(columns=pd.Index(["day", "close"]))
    out = pd.concat(frames, ignore_index=True).sort_values("day")
    return out.drop_duplicates(subset="day", keep="last")


def scan_dividend_gaps(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    *,
    symbols: Sequence[str],
    lookback: int = DEFAULT_EVENT_GAP_LOOKBACK,
) -> GapAudit:
    """窗口内「跌得像除息（幅度在涨跌停内、金额 ≥ 0.01）」的交易日，对照台账有无除息事件。"""
    universe = [str(item) for item in dict.fromkeys(symbols)]
    if not universe or lookback <= 0:
        return GapAudit(window=None, symbols=len(universe), gaps=0, backed=0)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT min(cal_date) FROM (SELECT cal_date FROM trade_calendar "
            "WHERE is_open = true AND cal_date <= %s ORDER BY cal_date DESC LIMIT %s) t",
            (trade_date, lookback + 2),
        )
        raw_start = require_row(cur.fetchone())[0]
        if raw_start is None:
            return GapAudit(window=None, symbols=len(universe), gaps=0, backed=0)
        start = _as_date(raw_start)
        cur.execute(
            "SELECT symbol, ex_date FROM corporate_event "
            "WHERE ex_date >= %s AND ex_date <= %s AND symbol = ANY(%s) "
            "AND (cash_per_share > 0 OR share_ratio > 0 OR alloc_ratio > 0)",
            (start, trade_date, universe),
        )
        events = {(str(row[0]), _as_date(row[1])) for row in cur.fetchall()}

    root = Path(data_dir)
    gaps = 0
    backed = 0
    hit_symbols = 0
    for symbol in universe:
        bars = _bars_window(root, symbol, start, trade_date)
        if len(bars) < 2:
            continue
        closes = numeric_series(bars["close"]).to_numpy()
        days = list(bars["day"])
        local = 0
        for index in range(1, len(closes)):
            prev, last = closes[index - 1], closes[index]
            if pd.isna(prev) or pd.isna(last) or prev <= 0:
                continue
            drop = float(prev) - float(last)
            if drop < MIN_GAP_AMOUNT or drop / float(prev) > MAX_GAP_RATIO:
                continue
            gaps += 1
            local += 1
            if (symbol, days[index]) in events:
                backed += 1
        if local:
            hit_symbols += 1
    return GapAudit(window=(start, trade_date), symbols=hit_symbols, gaps=gaps, backed=backed)


def check_dividend_gap_scan(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    *,
    symbols: Sequence[str],
    lookback: int = DEFAULT_EVENT_GAP_LOOKBACK,
) -> FreshnessCheck:
    """除息形态缺口计数**只做信息项**：票 58 提出的这条启发式在真实数据上被噪声淹没。

    实测（339 只成分、2026-10-05→10-30）：4,987 个「跌幅在涨跌停内且 ≥0.01 元」的交易日里，
    只有 70 个有台账除息事件——vendor 的 change/pct_change 按**不复权**前收计算，除息日本身
    不含任何可识别的内部信号，拿它当门禁会把真问题淹在 4,917 个假阳性里。
    """
    audit = scan_dividend_gaps(conn, data_dir, trade_date, symbols=symbols, lookback=lookback)
    window = f"{audit.window[0].isoformat()}→{audit.window[1].isoformat()}" if audit.window else "-"
    return FreshnessCheck(
        name="events_gap_scan",
        ok=True,
        detail=(
            f"{window} 内 {audit.gaps} 个除息形态下跌日（{audit.symbols} 只标的），"
            f"其中 {audit.backed} 个有 corporate_event 除息事件、{audit.unbacked} 个没有"
            "｜信息项：vendor change/pct_change 按不复权前收计算，除息日无内部信号，"
            "该启发式假阳性率过高，不进门禁（票 58 实测）"
        ),
        expected=trade_date.isoformat(),
    )


def check_events(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    *,
    universe: Sequence[str] | None = None,
    max_lag_days: int = DEFAULT_EVENT_LAG_DAYS,
    max_conflicts: int = DEFAULT_MAX_EVENT_CONFLICTS,
    max_zero_events: int = DEFAULT_MAX_ZERO_EVENT_SYMBOLS,
    gap_lookback: int = DEFAULT_EVENT_GAP_LOOKBACK,
    conflict_data_dir: Path | str | None = None,
    include_gap_scan: bool = True,
    scope_conflicts: bool = False,
) -> list[FreshnessCheck]:
    """事件族门禁：按源新鲜度 + 双源分歧 + 零事件标的（都卡），除息形态缺口只报告。

    `conflict_data_dir`：给出日线根目录后分歧按影响分级（票 59 验收 5）。它要逐标的读
    parquet，只给离线体检（`scripts/check_freshness.py`）用；日链走 `run_event_gate`
    不传，保持「全部走 SQL」，代价是分级不可用时全部照卡。
    `include_gap_scan=False` 跳过信息项（日链本来就不要它，没必要付逐标的读盘的钱）。
    `scope_conflicts=True` 把分歧清单限制在给定宇宙内：不是这个宇宙的标的起分歧，
    不该让整张仪表盘/整条链路陪着降级。
    """
    symbols = (
        [str(item) for item in dict.fromkeys(universe)]
        if universe is not None
        else _index_universe(data_dir, trade_date)
    )
    checks = [
        check_event_source_lag(conn, trade_date, max_lag_days=max_lag_days),
        check_event_conflicts(
            conn,
            data_dir=conflict_data_dir,
            symbols=symbols if scope_conflicts else None,
        ),
    ]
    if symbols:
        checks.append(check_event_symbol_coverage(conn, symbols, max_zero=max_zero_events))
        if include_gap_scan:
            checks.append(
                check_dividend_gap_scan(
                    conn, data_dir, trade_date, symbols=symbols, lookback=gap_lookback
                )
            )
    else:
        checks.append(
            FreshnessCheck(
                name="events_coverage",
                ok=False,
                detail=(
                    "没有可用的成分宇宙（data/snapshots 缺 CSI300 快照），"
                    "事件覆盖率与除息形态缺口均无法判定（未验证不等于通过）"
                ),
            )
        )
    return checks


EVENT_GATE_BLOCKING = ("events_lag", "events_conflicts", "events_coverage")


def run_event_gate(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    *,
    universe: Sequence[str] | None = None,
    max_lag_days: int = DEFAULT_EVENT_LAG_DAYS,
) -> list[FreshnessCheck]:
    """日终主链路用的事件门禁：只留会卡人的三项，全部走 SQL。

    除息形态缺口扫描要逐标的读日线分区，且实测假阳性淹没了真信号（本来只报告不卡），
    留给 `scripts/check_freshness.py`；放进日链会让一次对账变成几分钟磁盘 IO。
    """
    return [
        item
        for item in check_events(
            conn,
            data_dir,
            trade_date,
            universe=universe,
            max_lag_days=max_lag_days,
            include_gap_scan=False,
            scope_conflicts=universe is not None,
        )
        if item.name in EVENT_GATE_BLOCKING
    ]


def _index_universe(data_dir: Path | str, trade_date: date) -> list[str]:
    """当期 CSI300 成分（snap_date <= trade_date 的最近一期，防前视）。"""
    try:
        from quant.data.index_members import CSI300, load_members_asof

        found = load_members_asof(Path(data_dir), trade_date, CSI300)
    except Exception as exc:  # noqa: BLE001 - 成分缺失要报出来，不能当作无标的
        logger.warning("成分宇宙读取失败：{}", exc)
        return []
    if found is None:
        return []
    frame = found[1]
    if frame.empty or "symbol" not in frame.columns:
        return []
    return [str(item) for item in frame["symbol"].dropna().unique()]


def pipeline_steps(conn: Connection, trade_date: date) -> list[dict]:
    """当日最近一次 pipeline_run 的步骤明细（无运行记录则为空）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT steps FROM pipeline_run WHERE trade_date = %s ORDER BY run_id DESC LIMIT 1",
            (trade_date,),
        )
        row = cur.fetchone()
    return list((row[0] or []) if row else [])


def _published_names(steps: Sequence[dict]) -> dict[str, int]:
    """publish 明细：策略名 → 榜单条数。"""
    for step in steps:
        if step.get("name") == "publish":
            return dict((step.get("detail") or {}).get("published") or {})
    return {}


def filters_unavailable(steps: Sequence[dict]) -> dict[str, list[str]]:
    """主链路明细中因输入整列无值而被跳过的硬过滤：策略名 → 条件名。"""
    out: dict[str, list[str]] = {}
    for step in steps:
        if step.get("name") not in {"publish", "signals"}:
            continue
        detail = step.get("detail") or {}
        for key in ("unreliable", "filter_unavailable"):
            for name, items in dict(detail.get(key) or {}).items():
                out.setdefault(str(name), [str(item) for item in items])
    return out


def check_signals(
    conn: Connection,
    trade_date: date,
    strategy_ids: Sequence[int],
) -> FreshnessCheck:
    """榜单：全部目标策略都有当日 strategy_signal 记录，且硬过滤全部可判定。"""
    ids = list(dict.fromkeys(int(item) for item in strategy_ids))
    if not ids:
        return FreshnessCheck(name="signals", ok=True, detail="无 active 策略")
    steps = pipeline_steps(conn, trade_date)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT strategy_id, count(*) FROM strategy_signal "
            "WHERE trade_date = %s GROUP BY strategy_id",
            (trade_date,),
        )
        counts = {int(row[0]): int(row[1]) for row in cur.fetchall()}
        empty = [sid for sid in ids if counts.get(sid, 0) == 0]
        cur.execute(
            "SELECT strategy_id, name FROM strategy_config WHERE strategy_id = ANY(%s)",
            (ids,),
        )
        names_by_id: dict[int, str] = {int(row[0]): str(row[1]) for row in cur.fetchall()}
    published = _published_names(steps)
    ran_empty = [sid for sid in empty if names_by_id.get(sid) in published]
    # 0 条榜单是「跑通了但过滤后无候选」，与「压根没跑」不同：前者由 publish 明细背书
    missing = [sid for sid in empty if sid not in ran_empty]
    if missing:
        detail = f"缺 {len(missing)}/{len(ids)} 个策略：{missing[:10]}"
    elif ran_empty:
        detail = f"{len(ids)} 个策略当日齐备，其中 {len(ran_empty)} 个榜单为空"
    else:
        detail = f"{len(ids)} 个策略当日有榜单"
    if ran_empty:
        detail += "（主链路已跑，publish 记录 0 条）"
    # 票 57：库里比当日 publish 记录还多 ⇒ 旧榜没被清掉，多出来的是幽灵持仓行。
    # 只朝这个方向判：少了可能是别的写入方（如 confirm 回补），多了则一定是榜单不自洽。
    ghosts = {
        names_by_id[sid]: (counts.get(sid, 0), published[names_by_id[sid]])
        for sid in ids
        if names_by_id.get(sid) in published
        and counts.get(sid, 0) > int(published[names_by_id[sid]])
    }
    if ghosts:
        listed = "、".join(
            f"{name}[库里 {rows}＞publish {board}]"
            for name, (rows, board) in list(ghosts.items())[:5]
        )
        detail += f"；{len(ghosts)} 个配置的库内榜单多于当日 publish 记录（旧行未清）：{listed}"
    unavailable = filters_unavailable(steps)
    if unavailable:
        listed = "、".join(
            f"{name}[{'/'.join(items)}]" for name, items in list(unavailable.items())[:5]
        )
        detail += f"；{len(unavailable)} 个策略的硬过滤因输入整列无值被跳过：{listed}"
    return FreshnessCheck(
        name="signals",
        ok=not missing and not unavailable and not ghosts,
        detail=detail,
        expected=trade_date.isoformat(),
        coverage=(len(ids) - len(missing)) / len(ids),
    )


def check_freshness(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    *,
    factor_names: Sequence[str] | None = None,
    strategy_ids: Sequence[int] | None = None,
    coverage_threshold: float = DEFAULT_COVERAGE,
    max_files: int | None = None,
    min_history_days: int = 0,
    thickness_exempt: Sequence[str] | None = None,
    event_universe: Sequence[str] | None = None,
    event_max_lag_days: int = DEFAULT_EVENT_LAG_DAYS,
    include_news: bool = False,
    now: datetime | None = None,
) -> FreshnessReport:
    """执行日线/因子/榜单/幽灵值/事件族检查；未指定目标时从注册表与 active 策略解析。"""
    checked_at = now or datetime.now()
    names = list(factor_names) if factor_names is not None else _active_factor_names(conn)
    ids = list(strategy_ids) if strategy_ids is not None else _active_strategy_ids(conn)
    exempt = (
        list(thickness_exempt)
        if thickness_exempt is not None
        else (_structural_factor_names(conn) if min_history_days > 0 else [])
    )
    checks = [
        check_daily(
            data_dir,
            trade_date,
            coverage_threshold=coverage_threshold,
            max_files=max_files,
        ),
        check_factors(
            data_dir,
            trade_date,
            names,
            min_history_days=min_history_days,
            thickness_exempt=exempt,
        ),
        check_signals(conn, trade_date, ids),
        check_factor_phantoms(conn, data_dir, trade_date),
        *check_events(
            conn,
            data_dir,
            trade_date,
            universe=event_universe,
            max_lag_days=event_max_lag_days,
            conflict_data_dir=data_dir,
        ),
    ]
    if include_news:
        checks.append(_news_check(conn, trade_date))
    return FreshnessReport(
        trade_date=trade_date,
        checked_at=checked_at,
        checks=checks,
        window_open=freshness_window_open(trade_date, checked_at),
    )


def _news_check(conn: Connection, trade_date: date) -> FreshnessCheck:
    gate = news_freshness(conn, trade_date)
    return FreshnessCheck(
        name="news",
        # 三态里只有 pass 算通过：warn 要么零条要么失败占比高，都要进告警让人看见
        ok=gate.status == GATE_PASS,
        detail=f"[{gate.status}] {gate.detail}",
        latest=gate.latest_fetched_at.isoformat() if gate.latest_fetched_at else None,
        expected=trade_date.isoformat(),
        coverage=None,
    )


def alert_freshness(
    report: FreshnessReport,
    notifier: Notifier | None,
    webhook: str | None,
) -> bool:
    """未通过时发送一条告警；通知失败只记日志。"""
    if report.ok or notifier is None or not webhook:
        return False
    lines = [
        f"数据新鲜度 {report.trade_date.isoformat()} 未通过"
        f"（检查于 {report.checked_at.isoformat(timespec='seconds')}）"
    ]
    for check in report.checks:
        if not check.ok:
            lines.append(f"- {check.name}: {check.detail}")
    try:
        return bool(notifier.send(webhook, "\n".join(lines)))
    except Exception as exc:  # noqa: BLE001 - 告警失败不影响检查结果
        logger.error("新鲜度告警发送失败：{}", exc)
        return False


def check_and_alert(
    conn: Connection,
    data_dir: Path | str,
    trade_date: date,
    *,
    notifier: Notifier | None = None,
    webhook: str | None = None,
    factor_names: Sequence[str] | None = None,
    strategy_ids: Sequence[int] | None = None,
    coverage_threshold: float = DEFAULT_COVERAGE,
    max_files: int | None = None,
    min_history_days: int = 0,
    thickness_exempt: Sequence[str] | None = None,
    event_universe: Sequence[str] | None = None,
    event_max_lag_days: int = DEFAULT_EVENT_LAG_DAYS,
    include_news: bool = False,
    now: datetime | None = None,
) -> FreshnessReport:
    """检查并按窗口（收盘后 1 小时）决定是否告警。"""
    report = check_freshness(
        conn,
        data_dir,
        trade_date,
        factor_names=factor_names,
        strategy_ids=strategy_ids,
        coverage_threshold=coverage_threshold,
        max_files=max_files,
        min_history_days=min_history_days,
        thickness_exempt=thickness_exempt,
        event_universe=event_universe,
        event_max_lag_days=event_max_lag_days,
        include_news=include_news,
        now=now,
    )
    if report.window_open:
        report.alerted = alert_freshness(report, notifier, webhook)
    return report


def _active_factor_names(conn: Connection) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("SELECT name FROM factor_registry WHERE status = 'active' ORDER BY name")
        return [str(row[0]) for row in cur.fetchall()]


def _active_factor_categories(conn: Connection) -> dict[str, str]:
    """active 因子名 → 类别：幽灵值体检按类别判缺陷，PG 查询留在本模块。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT name, category FROM factor_registry WHERE status = 'active' ORDER BY name"
        )
        return {str(row[0]): str(row[1]) for row in cur.fetchall()}


def _structural_factor_names(conn: Connection) -> list[str]:
    """注册表标注 coverage_class=structural 的 active 因子（厚度门禁豁免名单）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name FROM factor_registry
            WHERE status = 'active' AND metadata->>'coverage_class' = 'structural'
            ORDER BY name
            """
        )
        return [str(row[0]) for row in cur.fetchall()]


def _active_strategy_ids(conn: Connection) -> list[int]:
    """与主链路同口径：同名只取最新 active 版本（backend._active_configs 的规则）。

    把 v1/v2 的历史版本也算进期望清单，会把「没跑旧版本」误报成漏榜。
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT strategy_id FROM (
                SELECT DISTINCT ON (name) strategy_id
                FROM strategy_config WHERE status = 'active'
                ORDER BY name, version DESC
            ) latest
            ORDER BY strategy_id
            """
        )
        return [int(row[0]) for row in cur.fetchall()]
