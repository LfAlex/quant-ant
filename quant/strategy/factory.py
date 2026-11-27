"""出厂配置：多因子综合 v1 / 价值低估值 v1 / 动量反转 v1 /
龙头战法 / 机构抱团 / 涨停洗盘 / 趋势跌停反包 / RPS 动量突破 / Sequoia-X 六策略。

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
    "fee": 0.0003,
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


def _sequoia_config(name: str, event: str, ranking: str | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "universe": "全A(含ST/涨跌停、仅剔停牌)",
        "factors": [{"name": ranking or event, "weight": 1.0, "pre": []}],
        "filters": {
            "board": _ALL_BOARDS,
            "st": True,
            "suspend": False,
            "limit": True,
            "factor_min": {event: 1.0},
        },
        "selection": {
            "top_n": 500,
            "max_weight": 1.0,
            "turnover_cap": None,
            "weighting": "fixed",
        },
        "backtest": _BACKTEST,
    }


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
        "backtest": _BACKTEST,
    },
    "Sequoia-Turtle": _sequoia_config(
        "Sequoia-Turtle", "sequoia_turtle_breakout", ranking="circ_mv"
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
}


def factory_config_dicts() -> list[dict[str, Any]]:
    """全部出厂配置的原始字典（深拷贝，供前端/测试使用）。"""
    return [copy.deepcopy(data) for data in FACTORY_CONFIGS.values()]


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
            status=status,
        )
        for config in configs
    ]
