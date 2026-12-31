"""票 98：CPCV、MinBTL、SPA 与退化检测。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from quant.backtest.multiple_testing import (
    DEGENERATE,
    cpcv,
    detect_degenerate,
    dsr,
    minbtl,
    spa_test,
)


def _series(seed: int = 4, size: int = 900) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.normal(0.001, 0.01, size)


def test_cpcv_produces_path_distribution_and_samples_above_limit() -> None:
    values = _series()

    full = cpcv(values, n_blocks=6, max_paths=20)
    limited = cpcv(values, n_blocks=6, max_paths=5, seed=7)

    assert full.status == "ok"
    assert full.details["n_paths"] == 20
    assert full.details["sampled_paths"] is False
    for key in ("median", "p05", "p95", "positive_ratio", "std"):
        assert math.isfinite(full.details[key])
    assert limited.details["n_paths"] == 5
    assert limited.details["sampled_paths"] is True


def test_dsr_uses_cpcv_distribution_not_single_point() -> None:
    values = _series()

    paths = cpcv(values, n_blocks=6, max_paths=20)
    from_distribution = dsr(values, paths.details["path_sharpes_daily"])
    single_point = dsr(values, n_trials=2, assumed_trial_sharpe_std=0.001)

    assert from_distribution.status == "ok"
    assert single_point.status == "ok"
    assert from_distribution.value != pytest.approx(single_point.value)
    assert from_distribution.value <= single_point.value


def test_minbtl_reports_six_years_two_hundred_trials_unreachable() -> None:
    result = minbtl(200, 1.0, observed_periods=6 * 252)

    assert result.status == "ok"
    assert result.details["sufficient"] is False
    assert result.value > 6 * 252
    assert result.details["required_years"] == pytest.approx(10.6, abs=0.2)
    assert result.details["max_supported_sharpe"] > 1.0

    long_enough = minbtl(200, 0.5, observed_periods=60 * 252)
    assert long_enough.details["sufficient"] is True


def test_spa_ignores_pure_noise_and_flags_stable_candidate() -> None:
    rng = np.random.default_rng(12)
    index = pd.bdate_range("2021-01-01", periods=500)
    noise = pd.DataFrame(
        rng.normal(0, 0.01, size=(len(index), 8)),
        index=index,
        columns=[f"noise_{number}" for number in range(8)],
    )
    noisy = spa_test(noise, n_bootstrap=300, block_size=10, seed=5)

    strong = noise.copy()
    strong["strong"] = 0.003 + rng.normal(0, 0.01, size=len(index))
    signal = spa_test(strong, n_bootstrap=300, block_size=10, seed=5)

    assert noisy.status == "ok"
    assert noisy.value is not None and noisy.value > 0.05
    assert signal.status == "ok"
    assert signal.value is not None and signal.value <= 0.05
    assert signal.details["best_candidate"] == "strong"


def test_degenerate_rejects_empty_concentration_and_zero_turnover() -> None:
    report = detect_degenerate(
        [0] * 8 + [5] * 2,
        stock_contributions=[0.5, 0.5],
        turnover=0.0,
    )

    assert report.degenerate is True
    assert report.status == DEGENERATE
    rules = {issue.rule for issue in report.issues}
    assert rules == {
        "empty_ratio",
        "single_stock_contribution",
        "turnover_too_low",
    }
    payload = report.to_dict()
    assert payload["status"] == DEGENERATE
    assert all(issue["code"] == DEGENERATE for issue in payload["issues"])


def test_degenerate_does_not_flag_normal_strategy() -> None:
    rng = np.random.default_rng(21)

    report = detect_degenerate(
        [5] * 200,
        daily_returns=rng.normal(0.0005, 0.01, size=200),
        stock_contributions=[1.0, 1.0, 1.0, 1.0],
        turnover=2.0,
    )

    assert report.degenerate is False
    assert report.status == "OK"
    assert report.issues == ()
