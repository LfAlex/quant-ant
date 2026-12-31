"""手册 53 条战法目录（§35.1 schema 的只读视图）。

状态语义：
- supported：已有出厂配置，可直接回测/进入自动信号；
- degraded：有日线近似配置或简化因子，但手册条件未完整复现，报告带降级原因；
- not_supported：当前不产生自动信号（缺数据或规则未闭合）。

`grade` 沿用手册第 30 节：A 日线可自动、B 需分时/板块/人工结构、C 规则未闭合
（C′ 需时点外部库的条目同样归入 C，并在 note 标注）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

_DEFAULT_FIELDS = ["hfq_close", "hfq_high", "hfq_low", "volume"]
_DAILY_DEP = "日线 OHLCV（后复权）"


@dataclass(frozen=True)
class DoctrineEntry:
    strategy_id: str
    name: str
    grade: str
    status: str
    factor_names: tuple[str, ...] = ()
    config_names: tuple[str, ...] = ()
    params: tuple[str, ...] = ()
    data_deps: tuple[str, ...] = (_DAILY_DEP,)
    required_fields: tuple[str, ...] = tuple(_DEFAULT_FIELDS)
    entry_timing: str = "close_next_open"
    degraded_reason: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id,
            "name": self.name,
            "grade": self.grade,
            "status": self.status,
            "factor_names": list(self.factor_names),
            "config_names": list(self.config_names),
            "params": list(self.params),
            "data_deps": list(self.data_deps),
            "required_fields": list(self.required_fields),
            "entry_timing": self.entry_timing,
            "degraded_reason": self.degraded_reason,
            "note": self.note,
        }


def _entry(
    strategy_id: str,
    name: str,
    grade: str,
    status: str,
    *,
    factors: Sequence[str] = (),
    configs: Sequence[str] = (),
    params: Sequence[str] = (),
    deps: Sequence[str] = (),
    fields: Sequence[str] = (),
    reason: str | None = None,
    note: str | None = None,
) -> DoctrineEntry:
    return DoctrineEntry(
        strategy_id=strategy_id,
        name=name,
        grade=grade,
        status=status,
        factor_names=tuple(factors),
        config_names=tuple(configs),
        params=tuple(params),
        data_deps=(_DAILY_DEP, *deps) if deps else (_DAILY_DEP,),
        required_fields=tuple(fields) if fields else tuple(_DEFAULT_FIELDS),
        degraded_reason=reason,
        note=note,
    )


STRATEGY_LIBRARY: tuple[DoctrineEntry, ...] = (
    _entry(
        "S01",
        "龙头战法",
        "B",
        "degraded",
        factors=("sector_strength", "leader_rank", "momentum_20", "limit_up_status"),
        configs=("龙头战法",),
        deps=("竞价额/撤单率/封单（缺失）", "涨停池", "板块时点归属"),
        fields=(*_DEFAULT_FIELDS, "limit_pool", "sector_strength"),
        reason="auction_data_missing",
        note="平台为日线近似（板块强度+龙头排名+涨停状态），竞价与封单条件未复现",
    ),
    _entry(
        "S02",
        "首板战法",
        "B",
        "not_supported",
        deps=("竞价额", "封单额", "分时"),
        note="封单/撤单率无数据源，只可人工或收盘近似",
    ),
    _entry(
        "S03",
        "一进二",
        "B",
        "not_supported",
        deps=("竞价额", "涨停池"),
        note="晋级率需竞价数据",
    ),
    _entry(
        "S04",
        "二进三",
        "B",
        "not_supported",
        deps=("涨停池",),
        note="连板晋级率可算但缺分时确认",
    ),
    _entry("S05", "打板（扫板/排板/回封）", "B", "not_supported", deps=("Level-2 逐笔", "封单额")),
    _entry("S06", "半路战法", "B", "not_supported", deps=("盘中累计成交额", "分时")),
    _entry("S07", "弱转强", "B", "not_supported", deps=("集合竞价", "分时")),
    _entry("S08", "龙头首阴", "B", "not_supported", deps=("涨停池",)),
    _entry("S09", "反包", "B", "not_supported", deps=("涨停池",)),
    _entry(
        "S10",
        "龙回头/二波低吸",
        "B",
        "degraded",
        factors=("s10_second_wave",),
        configs=("S10龙回头",),
        params=("kv_shrink", "atr_stop_m_short", "reentry_cooldown"),
        deps=("涨停池",),
        reason="daily_only_approximation",
        note="第一波涨幅/回调比例/DIF 回零轴未完整复现，仅日线缩量回调+收复首板高",
    ),
    _entry("S11", "翘板/地天板", "B", "not_supported", deps=("Level-2 逐笔", "分时")),
    _entry("S12", "集合竞价", "B", "not_supported", deps=("集合竞价",)),
    _entry(
        "S13",
        "情绪周期",
        "B",
        "not_supported",
        deps=("涨停池", "炸板率"),
        params=("emo_gate_low", "emo_gate_high", "emo_overheat"),
        note="情绪分已有因子，但周期相位判定未做成独立策略",
    ),
    _entry("S14", "卡位/补涨龙", "B", "not_supported", deps=("题材时点归属", "涨停池")),
    _entry(
        "S15",
        "N 字",
        "B",
        "degraded",
        factors=("s15_n_pattern",),
        configs=("S15N字",),
        params=("reentry_cooldown",),
        deps=("涨停池",),
        reason="daily_only_approximation",
        note="首板→缩量回调→收复首板高的日线近似",
    ),
    _entry("S16", "首板低吸", "B", "not_supported", deps=("分时", "涨停池")),
    _entry("S17", "尾盘板", "B", "not_supported", deps=("分时", "Level-2 逐笔")),
    _entry("S18", "加速板", "B", "not_supported", deps=("分时", "涨停池")),
    _entry(
        "S19",
        "均线趋势低吸",
        "A",
        "supported",
        factors=("s19_pullback_signal",),
        configs=("S19均线趋势低吸",),
        params=("rps_s19", "kv_shrink", "atr_stop_m_short", "beta_structure"),
    ),
    _entry(
        "S20",
        "平台/箱体突破",
        "A",
        "supported",
        factors=("s20_box_breakout",),
        configs=("S20箱体突破",),
        params=("box_window", "box_tol_atr", "box_gap_days", "bw_compress", "kv_expand"),
    ),
    _entry(
        "S21",
        "回踩确认",
        "A",
        "supported",
        factors=("s21_retest_confirm",),
        configs=("S21回踩确认",),
        params=("box_tol_atr", "kv_shrink"),
    ),
    _entry(
        "S22",
        "量价齐升/机构抱团",
        "B",
        "degraded",
        factors=("roe_stable_8q", "pe_pct_3y", "turnover_low"),
        configs=("机构抱团",),
        reason="daily_only_approximation",
        note="平台用财务+换手近似，量价齐升的盘中口径未复现",
    ),
    _entry(
        "S23",
        "波段主升",
        "A",
        "not_supported",
        note="A 级日线可自动，当前暂无出厂配置（待排期）",
    ),
    _entry(
        "S24",
        "年线突破",
        "A",
        "supported",
        factors=("s24_yearline_break",),
        configs=("S24年线突破",),
        params=("kv_expand", "atr_stop_m_swing"),
    ),
    _entry(
        "S25",
        "缩量回踩",
        "A",
        "supported",
        factors=("s25_shrink_pullback",),
        configs=("S25缩量回踩",),
        params=("kv_flat", "atr_stop_m_short"),
    ),
    _entry(
        "S26",
        "超跌反弹",
        "A",
        "supported",
        factors=("s26_oversold_rebound",),
        configs=("S26超跌反弹",),
        params=("emo_gate_low", "atr_stop_m_short"),
    ),
    _entry(
        "S27",
        "缺口",
        "A",
        "supported",
        factors=("s27_gap_reclaim",),
        configs=("S27缺口回踩",),
        params=("atr_stop_m_short",),
    ),
    _entry(
        "S28",
        "多头排列初期",
        "A",
        "supported",
        factors=("s28_ma_expansion",),
        configs=("S28多头排列初期",),
        params=("atr_stop_m_swing", "beta_structure"),
    ),
    _entry(
        "S29",
        "缠论（一/二/三买）",
        "B",
        "degraded",
        factors=("chan_zhongshu_position",),
        configs=("缠论三买", "缠论底背驰", "缠论笔上攻"),
        reason="simplified_chan",
        note="平台为简化缠论（含包含合并），不等同手册原口径",
    ),
    _entry(
        "S30",
        "三重滤网",
        "A",
        "supported",
        factors=("s30_triple_screen",),
        configs=("S30三重滤网",),
        params=("div_area_ratio", "atr_stop_m_swing"),
        deps=("周线重采样",),
    ),
    _entry("S31", "波浪", "C", "not_supported", note="缺数浪算法，不产生自动信号"),
    _entry("S32", "江恩", "C", "not_supported", note="缺基准长度，只作其他战法加分项"),
    _entry(
        "S33",
        "MACD/量价背离",
        "A",
        "supported",
        factors=("s33_divergence",),
        configs=("S33背离反转",),
        params=("div_area_ratio_s33", "atr_stop_m_swing"),
    ),
    _entry(
        "S34",
        "箱体高抛低吸",
        "A",
        "supported",
        factors=("s34_box_reversion",),
        configs=("S34箱体低吸",),
        params=("box_window", "box_tol_atr"),
    ),
    _entry(
        "S35",
        "道氏",
        "B",
        "degraded",
        factors=("s35_dow_confirm",),
        configs=("S35道氏确认",),
        params=("swing_k", "atr_stop_m_swing", "beta_structure"),
        reason="daily_only_approximation",
        note="摆动点由日线分型近似，未做人工结构标注",
    ),
    _entry(
        "S36",
        "K 线形态",
        "C",
        "not_supported",
        note="仅锤子线/吞没可编码，其余形态不进自动信号",
    ),
    _entry(
        "S37",
        "筹码分布",
        "B",
        "degraded",
        factors=("s37_chip_concentration",),
        configs=("S37筹码集中",),
        deps=("筹码分布 CYQ90（缺失）",),
        fields=("cyq90",),
        reason="chip_data_missing",
        note="无 CYQ90 数据，因子输出 NaN，不伪造数值",
    ),
    _entry(
        "S38",
        "海龟法则",
        "A",
        "supported",
        factors=("s38_turtle_20_10",),
        configs=("S38海龟20_10",),
        params=("atr_stop_m_swing",),
    ),
    _entry(
        "S39",
        "价值回归",
        "C",
        "not_supported",
        deps=("时点财务库", "公告时点"),
        fields=("pe_ttm", "pb", "roe"),
        note="C′ 需时点外部库；平台财务仅约 354 只有历史",
    ),
    _entry(
        "S40",
        "成长股",
        "C",
        "not_supported",
        deps=("时点财务库",),
        fields=("roe", "profit_yoy"),
        note="C′ 需时点外部库",
    ),
    _entry(
        "S41",
        "困境反转",
        "C",
        "not_supported",
        deps=("时点财务库", "公告时点"),
        note="C′ 需时点外部库",
    ),
    _entry(
        "S42",
        "高股息",
        "C",
        "not_supported",
        deps=("分红明细（缺失）",),
        note="C′ 分红方案实施公告不足",
    ),
    _entry(
        "S43",
        "事件驱动",
        "B",
        "not_supported",
        deps=("事件公告时点", "停牌换手"),
    ),
    _entry(
        "S44",
        "周期股",
        "C",
        "not_supported",
        deps=("行业财务时点",),
        note="C′ 需时点外部库",
    ),
    _entry(
        "S45",
        "行业轮动",
        "B",
        "not_supported",
        deps=("板块时点归属", "资金流口径"),
        params=("rps_threshold",),
    ),
    _entry(
        "S46",
        "指数定期不定额",
        "C",
        "not_supported",
        deps=("指数估值分位时点",),
        note="C′ 需时点外部库",
    ),
    _entry(
        "S47",
        "可转债",
        "C",
        "not_supported",
        deps=("转债条款库",),
        note="C′ 无转债价格/溢价/强赎数据",
    ),
    _entry(
        "S48",
        "日内做 T",
        "B",
        "not_supported",
        deps=("5 分钟线",),
        note="需分钟线存储（票 45）",
    ),
    _entry(
        "S49",
        "ETF 套利",
        "C",
        "not_supported",
        deps=("IOPV/申赎清单",),
        note="C′ 需基金公司数据",
    ),
    _entry(
        "S50",
        "打新/申购",
        "C",
        "not_supported",
        deps=("申购规则/中签率",),
        note="C′ 需发行与配售数据",
    ),
    _entry(
        "S51",
        "公开事件日历潜伏",
        "B",
        "not_supported",
        deps=("事件日历", "公告时点"),
    ),
    _entry(
        "S52",
        "龙虎榜跟随",
        "B",
        "not_supported",
        deps=("龙虎榜席位净买",),
        fields=(*_DEFAULT_FIELDS, "lhb_net"),
        note="已有 lhb_net 因子，尚未做成独立策略",
    ),
    _entry(
        "S53",
        "网格/量化",
        "B",
        "not_supported",
        deps=("区间/Atr 网格",),
        note="需日内或日频网格执行器",
    ),
)


def library_entries() -> list[dict[str, Any]]:
    return [entry.to_dict() for entry in STRATEGY_LIBRARY]


def library_summary(entries: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    items = list(entries if entries is not None else library_entries())
    by_status = {"supported": 0, "degraded": 0, "not_supported": 0}
    by_grade = {"A": 0, "B": 0, "C": 0}
    for item in items:
        by_status[item["status"]] = by_status.get(item["status"], 0) + 1
        by_grade[item["grade"]] = by_grade.get(item["grade"], 0) + 1
    return {"total": len(items), **by_status, "by_grade": by_grade}


def _run_summary(run: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not run:
        return None
    metrics = run.get("metrics") or {}
    return {
        "run_id": run.get("run_id"),
        "status": run.get("status"),
        "created_at": run.get("created_at"),
        "total_return": metrics.get("total_return"),
        "max_drawdown": metrics.get("max_drawdown"),
        "sharpe_ratio": metrics.get("sharpe_ratio"),
        "n_trades": metrics.get("n_trades"),
        "error": run.get("error"),
    }


def build_library_payload(
    strategies: Sequence[Mapping[str, Any]],
    runs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """合并战法目录、已保存策略与最近一次回测摘要。"""
    latest_by_name: dict[str, Mapping[str, Any]] = {}
    for item in sorted(strategies, key=lambda row: row.get("version") or 0, reverse=True):
        latest_by_name.setdefault(str(item.get("name")), item)
    run_by_name: dict[str, Mapping[str, Any]] = {}
    for run in runs:
        name = run.get("strategy_name")
        if name:
            run_by_name.setdefault(str(name), run)

    entries: list[dict[str, Any]] = []
    for doctrine in STRATEGY_LIBRARY:
        payload = doctrine.to_dict()
        saved: Mapping[str, Any] | None = None
        last_run: Mapping[str, Any] | None = None
        for config_name in doctrine.config_names:
            if saved is None:
                saved = latest_by_name.get(config_name)
            if last_run is None:
                last_run = run_by_name.get(config_name)
        payload["saved"] = dict(saved) if saved else None
        payload["last_backtest"] = _run_summary(last_run)
        entries.append(payload)
    return {"summary": library_summary(entries), "entries": entries}
