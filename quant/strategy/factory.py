"""出厂配置：多因子综合 v1 / 价值低估值 v1 / 动量反转 v1 /
龙头战法 / 机构抱团 / 涨停洗盘 / 趋势跌停反包 / RPS 动量突破 / Sequoia-X 六策略 /
缠论三买·底背驰·笔上攻三策略。

规格：详细设计 §7.1 + P2 票 34/35。配置均可克隆、版本化，并带血缘写入 strategy_config。
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import date
from typing import Any

from psycopg.connection import Connection

from quant.strategy.config import SavedStrategy, StrategyConfig
from quant.strategy.feasibility import FeasibilityGate, require_feasible

_BACKTEST = {
    "start": "2019-01-01",
    "end": "2025-12-31",
    "benchmark": "000300.SH",
    "deal": "T1_open",
    "fee": 1.0,
    "stamp": 0.0005,
    "slippage": 0.001,
    "participation_cap": 0.1,
    "initial_cash": 1000000,
}

_ALL_BOARDS = ["主板", "创业板", "科创板", "北交所"]

# 打板/短线配置必须带次日确认规则（票 36）：阈值最终由历史统计生成，
# 这里只给出搜索空间与最小样本量。
_SHORT_TERM_RULES: dict[str, Any] = {
    "style": "short_term",
    "confirm": {
        "open_gap_bounds": [-0.02, 0.07],
        "money_rate_bounds": [0.3, 5.0],
        "min_history_samples": 20,
        "hit_rate_floor": 0.45,
        "lookback_days": 120,
        "intraday_confirm": True,
    },
}

# 趋势/突破类：跌回买入前最近一根阳线低点即结构破坏；趋势利润用 ratchet
# 跟踪（1R 保本、2R 吊灯），不再用固定 R 止盈封顶（票 86）。
_SEQUOIA_EXIT: dict[str, Any] = {
    "stop_loss_mode": "candle_low",
    "stop_lookback": 10,
    "stop_loss": 0.07,
    "trailing_take_profit": "ratchet",
    "max_holding_days": 30,
    "cooldown_days": 5,
}


def _sequoia_config(
    name: str,
    event: str,
    ranking: str | None = None,
    exit_rules: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    universe = "全A(剔除ST/停牌，保留涨跌停)"
    if note:
        universe = f"{universe}；{note}"
    return {
        "name": name,
        "universe": universe,
        "factors": [{"name": ranking or event, "weight": 1.0, "pre": []}],
        "filters": {
            "board": _ALL_BOARDS,
            # FilterConfig 语义：True = 允许该状态；False = 排除。
            "st": False,
            "suspend": False,
            "limit": True,
            "mktcap": [30, 3000],
            "factor_min": {event: 1.0},
        },
        "selection": {
            "top_n": 30,
            "max_weight": 0.10,
            "turnover_cap": 0.5,
            "weighting": "fixed",
        },
        "exit_rules": dict(exit_rules or _SEQUOIA_EXIT),
        "backtest": _BACKTEST,
    }


def _war_trend_config(
    name: str,
    signal: str,
    *,
    threshold: float = 1.0,
    exit_rules: dict[str, Any] | None = None,
    degraded_reason: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "universe": "全A可交易(剔除ST/停牌/涨跌停)",
        "factors": [{"name": signal, "weight": 1.0, "pre": []}],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 3000],
            "factor_min": {signal: threshold},
        },
        "selection": {
            "top_n": 10,
            "max_weight": 0.1,
            "turnover_cap": 0.5,
            "weighting": "fixed",
        },
        "exit_rules": dict(exit_rules or _SEQUOIA_EXIT),
        "backtest": _BACKTEST,
    }
    if degraded_reason is not None:
        payload["degraded"] = True
        payload["degraded_reason"] = degraded_reason
    return payload


FACTORY_CONFIGS: dict[str, dict[str, Any]] = {
    "多因子综合v1": {
        "name": "多因子综合v1",
        "universe": "全A可交易(沪/深主板+创业板+科创板+北交所, 含退市)",
        "factors": [
            {
                "name": "momentum_20",
                "weight": 0.30,
                "pre": ["winsorize", "zscore", "neutralize_industry"],
            },
            {"name": "roe_ttm", "weight": 0.20, "pre": ["zscore", "neutralize_size"]},
            {"name": "margin_change_5d", "weight": 0.25, "pre": ["zscore"]},
            {"name": "turnover_5d", "weight": 0.10, "pre": ["winsorize", "zscore"]},
            {"name": "limit_up_status", "weight": 0.15, "pre": []},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 1000],
            "industry_exclude": ["银行"],
        },
        "selection": {
            "top_n": 30,
            "max_weight": 0.05,
            "turnover_cap": 0.3,
            "weighting": "ic_weighted",
        },
        "exit_rules": {
            "stop_loss": 0.08,
            "take_profit_r": 2.0,
            "max_holding_days": 40,
            "cooldown_days": 3,
        },
        "backtest": _BACKTEST,
    },
    "价值低估值v1": {
        "name": "价值低估值v1",
        "universe": "全A可交易(剔除金融)",
        "factors": [
            {
                "name": "pe_ttm",
                "weight": 0.45,
                "pre": ["winsorize", "zscore", "neutralize_size"],
            },
            {
                "name": "pb",
                "weight": 0.25,
                "pre": ["winsorize", "zscore", "neutralize_size"],
            },
            {"name": "roe_ttm", "weight": 0.30, "pre": ["zscore", "neutralize_size"]},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 2000],
            "industry_exclude": ["银行", "非银金融"],
            "roe_min": 0.08,
            "debt_ratio_max": 0.7,
        },
        "selection": {
            "top_n": 30,
            "max_weight": 0.05,
            "turnover_cap": 0.3,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.10,
            "take_profit_r": 2.0,
            "max_holding_days": 60,
            "cooldown_days": 5,
        },
        "backtest": _BACKTEST,
    },
    "动量反转v1": {
        "name": "动量反转v1",
        "universe": "全A可交易(剔除金融)",
        "factors": [
            {"name": "momentum_20", "weight": 0.50, "pre": ["winsorize", "zscore"]},
            {"name": "ma_cross", "weight": 0.20, "pre": ["zscore"]},
            {"name": "rsi_14", "weight": 0.30, "pre": ["zscore", "negate"]},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 1000],
            "industry_exclude": ["银行"],
        },
        "selection": {
            "top_n": 30,
            "max_weight": 0.05,
            "turnover_cap": 0.3,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.06,
            "take_profit_r": 1.5,
            "max_holding_days": 15,
            "cooldown_days": 3,
        },
        "backtest": _BACKTEST,
    },
    "龙头战法": {
        "name": "龙头战法",
        "universe": "全A可交易(概念板块成分)",
        "factors": [
            {"name": "sector_strength", "weight": 0.35, "pre": ["zscore"]},
            {"name": "leader_rank", "weight": 0.35, "pre": ["zscore"]},
            {"name": "momentum_20", "weight": 0.15, "pre": ["winsorize", "zscore"]},
            {"name": "limit_up_status", "weight": 0.15, "pre": []},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 3000],
            "industry_exclude": ["银行"],
        },
        "selection": {
            "top_n": 15,
            "max_weight": 0.1,
            "turnover_cap": 0.3,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.06,
            "take_profit_r": 2.0,
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
        "backtest": _BACKTEST,
    },
    "机构抱团": {
        "name": "机构抱团",
        "universe": "全A可交易(剔除金融)",
        "factors": [
            {"name": "roe_stable_8q", "weight": 0.40, "pre": []},
            {"name": "pe_pct_3y", "weight": 0.35, "pre": ["zscore"]},
            {"name": "turnover_low", "weight": 0.25, "pre": ["zscore"]},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [50, 8000],
            "industry_exclude": ["银行", "非银金融"],
            "roe_min": 0.15,
            # pe_pct_3y 面板宽度结构性封顶（~310/5569）且与另两条无交集，做硬约束等于常空榜（票 53）
            "factor_min": {
                "roe_stable_8q": 1.0,
                "turnover_low": 0.40,
            },
        },
        "selection": {
            "top_n": 20,
            "max_weight": 0.1,
            "turnover_cap": 0.2,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.10,
            "take_profit_r": 2.5,
            "max_holding_days": 60,
            "cooldown_days": 5,
        },
        "backtest": _BACKTEST,
    },
    "涨停洗盘": {
        "name": "涨停洗盘",
        "universe": "全A可交易(剔除ST/停牌/涨跌停)",
        **_SHORT_TERM_RULES,
        "factors": [
            {"name": "limit_shakeout", "weight": 0.70, "pre": []},
            {"name": "rps_120", "weight": 0.30, "pre": ["zscore"]},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 3000],
            "industry_exclude": ["银行"],
            "factor_min": {"limit_shakeout": 1.0},
        },
        "selection": {
            "top_n": 10,
            "max_weight": 0.10,
            "turnover_cap": 0.5,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.05,
            "take_profit_r": 2.0,
            "max_holding_days": 10,
            "cooldown_days": 5,
        },
        "backtest": _BACKTEST,
    },
    "趋势跌停反包": {
        "name": "趋势跌停反包",
        "universe": "全A可交易(剔除ST/停牌/涨跌停)",
        **_SHORT_TERM_RULES,
        "factors": [
            {"name": "limit_down_reversal", "weight": 0.60, "pre": []},
            {"name": "momentum_20", "weight": 0.40, "pre": ["winsorize", "zscore"]},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 3000],
            "industry_exclude": ["银行"],
            "factor_min": {"limit_down_reversal": 1.0},
        },
        "selection": {
            "top_n": 10,
            "max_weight": 0.10,
            "turnover_cap": 0.5,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.05,
            "take_profit_r": 1.5,
            "max_holding_days": 10,
            "cooldown_days": 5,
        },
        "backtest": _BACKTEST,
    },
    "RPS 动量突破": {
        "name": "RPS 动量突破",
        "universe": "全A可交易(剔除ST/停牌/涨跌停)",
        **_SHORT_TERM_RULES,
        "factors": [
            {"name": "rps_breakout", "weight": 0.60, "pre": []},
            {"name": "rps_120", "weight": 0.40, "pre": ["zscore"]},
        ],
        "filters": {
            "board": _ALL_BOARDS,
            "st": False,
            "suspend": False,
            "limit": False,
            "mktcap": [20, 5000],
            "industry_exclude": ["银行"],
            "factor_min": {"rps_breakout": 1.0, "rps_120": 0.90},
        },
        "selection": {
            "top_n": 20,
            "max_weight": 0.08,
            "turnover_cap": 0.4,
            "weighting": "fixed",
        },
        "exit_rules": {
            "stop_loss": 0.05,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 15,
            "cooldown_days": 5,
        },
        "backtest": _BACKTEST,
    },
    "Sequoia-Turtle": _sequoia_config(
        "Sequoia-Turtle",
        "sequoia_turtle_breakout",
        ranking="circ_mv",
        note="突破池内按流通市值 circ_mv 降序，保留原策略口径",
    ),
    "Sequoia-MaVolume": _sequoia_config("Sequoia-MaVolume", "sequoia_ma_volume"),
    "Sequoia-HighTightFlag": _sequoia_config("Sequoia-HighTightFlag", "sequoia_high_tight_flag"),
    "Sequoia-LimitUpShakeout": _sequoia_config(
        "Sequoia-LimitUpShakeout", "sequoia_limit_up_shakeout"
    ),
    "Sequoia-UptrendLimitDown": _sequoia_config(
        "Sequoia-UptrendLimitDown", "sequoia_uptrend_limit_down"
    ),
    "Sequoia-RpsBreakout": _sequoia_config("Sequoia-RpsBreakout", "sequoia_rps_breakout"),
    # 缠论：事件因子只认「已收口」的笔，最后一笔未定笔不产生信号。
    # 三买/笔上攻跟趋势，止损放买入前最近阳线低点，利润用 ratchet 跟踪；
    # 底背驰在下跌末端介入，保留固定 R 止盈并给足 40 日修复窗口。
    "缠论三买": _sequoia_config(
        "缠论三买",
        "chan_third_buy",
        ranking="chan_zhongshu_position",
        exit_rules={
            "stop_loss_mode": "candle_low",
            "stop_lookback": 10,
            "stop_loss": 0.06,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 30,
            "cooldown_days": 5,
        },
    ),
    "缠论底背驰": _sequoia_config(
        "缠论底背驰",
        "chan_bottom_divergence",
        ranking="chan_zhongshu_position",
        exit_rules={
            "stop_loss_mode": "candle_low",
            "stop_lookback": 10,
            "stop_loss": 0.08,
            "take_profit_r": 2.0,
            "max_holding_days": 40,
            "cooldown_days": 5,
        },
    ),
    "缠论笔上攻": _sequoia_config(
        "缠论笔上攻",
        "chan_bi_direction",
        ranking="chan_zhongshu_position",
        exit_rules={
            "stop_loss_mode": "candle_low",
            "stop_lookback": 10,
            "stop_loss": 0.06,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
    ),
    # 手册 A 层趋势回踩族（票 78）：信号为收盘确认，出场先用手册 R 目标的
    # pct/candle_low 近似；MA20-1ATR / 年线跟踪止损待票 81 的 exit_rules 扩展。
    "S19均线趋势低吸": _war_trend_config(
        "S19均线趋势低吸",
        "s19_pullback_signal",
        threshold=0.75,
        exit_rules={
            "stop_loss_mode": "candle_low",
            "stop_lookback": 10,
            "stop_loss": 0.08,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 30,
            "cooldown_days": 5,
        },
    ),
    "S21回踩确认": _war_trend_config(
        "S21回踩确认",
        "s21_retest_confirm",
        exit_rules={
            "stop_loss": 0.05,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
    ),
    "S24年线突破": _war_trend_config(
        "S24年线突破",
        "s24_yearline_break",
        exit_rules={
            "stop_loss": 0.08,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 60,
            "cooldown_days": 10,
        },
    ),
    "S25缩量回踩": _war_trend_config(
        "S25缩量回踩",
        "s25_shrink_pullback",
        exit_rules={
            "stop_loss": 0.06,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
    ),
    "S28多头排列初期": _war_trend_config(
        "S28多头排列初期",
        "s28_ma_expansion",
        exit_rules={
            "stop_loss": 0.07,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 30,
            "cooldown_days": 5,
        },
    ),
    # 手册 A 层突破/区间族（票 79）：S38 的 10 日新低离场用 exit_rules
    # donchian_10 模式直接表达；S20/S34 的箱体边界止盈止损先以 pct+R 近似，
    # 精确的「跌回箱体 / 上轨-0.3ATR」待票 81 退出规则升级。
    "S20箱体突破": _war_trend_config(
        "S20箱体突破",
        "s20_box_breakout",
        exit_rules={
            "stop_loss": 0.06,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
    ),
    "S34箱体低吸": _war_trend_config(
        "S34箱体低吸",
        "s34_box_reversion",
        exit_rules={
            "stop_loss": 0.05,
            "take_profit_r": 2.0,
            "max_holding_days": 15,
            "cooldown_days": 5,
        },
    ),
    "S38海龟20_10": _war_trend_config(
        "S38海龟20_10",
        "s38_turtle_20_10",
        exit_rules={
            "stop_loss_mode": "donchian_10",
            "donchian_window": 10,
            "cooldown_days": 5,
        },
    ),
    # 手册 A 层反转/背离/滤网族（票 80）：MA20/EMA13/摆动低点等精确止损止盈
    # 先以 pct/candle_low + R 近似，精确规则待票 81。
    "S26超跌反弹": _war_trend_config(
        "S26超跌反弹",
        "s26_oversold_rebound",
        exit_rules={
            "stop_loss": 0.08,
            "take_profit_r": 2.0,
            "max_holding_days": 15,
            "cooldown_days": 10,
        },
    ),
    "S27缺口回踩": _war_trend_config(
        "S27缺口回踩",
        "s27_gap_reclaim",
        exit_rules={
            "stop_loss": 0.05,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 10,
            "cooldown_days": 5,
        },
    ),
    "S30三重滤网": _war_trend_config(
        "S30三重滤网",
        "s30_triple_screen",
        exit_rules={
            "stop_loss_mode": "candle_low",
            "stop_lookback": 10,
            "stop_loss": 0.07,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 30,
            "cooldown_days": 5,
        },
    ),
    "S33背离反转": _war_trend_config(
        "S33背离反转",
        "s33_divergence",
        exit_rules={
            "stop_loss": 0.06,
            "take_profit_r": 2.0,
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
    ),
    # 手册 B 层日线降级族（票 82）：全部带 degraded 标记，安装时强制 draft，
    # 不进入模拟组合默认跟随；S37 无 CYQ90 数据，因子输出 NaN 并记缺失。
    "S10龙回头": _war_trend_config(
        "S10龙回头",
        "s10_second_wave",
        exit_rules={
            "stop_loss_mode": "atr",
            "atr_stop_mult": 1.0,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 20,
            "cooldown_days": 5,
        },
        degraded_reason="daily_only_approximation",
    ),
    "S15N字": _war_trend_config(
        "S15N字",
        "s15_n_pattern",
        exit_rules={
            "stop_loss": 0.06,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 15,
            "cooldown_days": 5,
        },
        degraded_reason="daily_only_approximation",
    ),
    "S35道氏确认": _war_trend_config(
        "S35道氏确认",
        "s35_dow_confirm",
        exit_rules={
            "stop_loss_mode": "structure",
            "stop_loss": 0.07,
            "trailing_take_profit": "ratchet",
            "max_holding_days": 30,
            "cooldown_days": 5,
        },
        degraded_reason="daily_only_approximation",
    ),
    "S37筹码集中": _war_trend_config(
        "S37筹码集中",
        "s37_chip_concentration",
        exit_rules={
            "stop_loss": 0.08,
            "max_holding_days": 20,
            "cooldown_days": 10,
        },
        degraded_reason="chip_data_missing",
    ),
}


def factory_config_dicts() -> list[dict[str, Any]]:
    """全部出厂配置的原始字典（深拷贝，供前端/测试使用）。"""
    return [copy.deepcopy(data) for data in FACTORY_CONFIGS.values()]


def factory_template_dict(name: str) -> dict[str, Any]:
    """单个出厂模板的原始字典（深拷贝）；研究编译用，不触发安装。"""
    if name not in FACTORY_CONFIGS:
        raise KeyError(f"未知出厂配置 {name!r}，可选：{list(FACTORY_CONFIGS)}")
    return copy.deepcopy(FACTORY_CONFIGS[name])


def factory_configs() -> list[StrategyConfig]:
    return [StrategyConfig.from_dict(data) for data in FACTORY_CONFIGS.values()]


def get_factory_config(name: str) -> StrategyConfig:
    if name not in FACTORY_CONFIGS:
        raise KeyError(f"未知出厂配置 {name!r}，可选：{list(FACTORY_CONFIGS)}")
    return StrategyConfig.from_dict(FACTORY_CONFIGS[name])


def install_factory_configs(
    conn: Connection,
    *,
    data_snapshot_date: date | None = None,
    factor_versions: Mapping[str, int] | None = None,
    status: str = "active",
    feasibility: FeasibilityGate | None = None,
    trade_date: date | None = None,
) -> list[SavedStrategy]:
    """将全部出厂配置写入 strategy_config（幂等：同配置不重复建版本）。

    `feasibility` 给定时先做阈值可满足性体检：任一配置的因子阈值在全市场无交集
    ⇒ 抛 `ThresholdInfeasible`，一个都不写（不允许「激活了但永远空榜」）。
    体检拿不到数据时是 `not_measured`/`data_unavailable`，只留痕不阻断——
    缺数据不能伪装成配置无效，也不能伪装成体检通过。
    """
    from quant.strategy.store import save_strategy_config

    configs = factory_configs()
    if status == "active" and feasibility is not None:
        require_feasible(
            [feasibility(config, trade_date) for config in configs],
            action="安装出厂配置",
        )

    return [
        save_strategy_config(
            conn,
            config,
            data_snapshot_date=data_snapshot_date,
            factor_versions=factor_versions,
            status="draft" if config.degraded else status,
        )
        for config in configs
    ]
