"""票 97：PSR / DSR / CSCV-PBO / 置换检验公共实现。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from scipy import stats

from quant.backtest.multiple_testing import (
    dsr,
    expected_max_sharpe,
    pbo,
    permutation_test,
    psr,
    psr_from_moments,
    sample_sharpe,
)


def _returns(seed: int = 7, size: int = 400) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.normal(0.0008, 0.01, size)


def test_psr_matches_hand_calculation() -> None:
    values = _returns()
    sharpe = float(np.mean(values) / np.std(values, ddof=1))
    skewness = float(stats.skew(values, bias=False))
    kurtosis = float(stats.kurtosis(values, fisher=False, bias=False))
    sr_star = 0.02
    denominator = 1 - skewness * sharpe + (kurtosis - 1) / 4 * sharpe**2
    z_score = (sharpe - sr_star) * math.sqrt(len(values) - 1) / math.sqrt(denominator)
    expected = float(stats.norm.cdf(z_score))

    result = psr(values, sr_star)

    assert result.status == "ok"
    assert result.value == pytest.approx(expected, abs=1e-9)
    assert result.details["n"] == len(values)
    assert result.details["skewness"] == pytest.approx(skewness)
    assert result.details["kurtosis"] == pytest.approx(kurtosis)


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        (np.zeros(10), "样本不足"),
        (np.full(100, 0.001), "零波动"),
    ],
)
def test_psr_returns_indeterminate(values: np.ndarray, reason: str) -> None:
    result = psr(values, 0.0)

    assert result.status == "indeterminate"
    assert result.value is None
    assert reason in (result.reason or "")


def test_psr_nonpositive_denominator_is_indeterminate() -> None:
    result = psr_from_moments(0.3, 100, skewness=10.0, kurtosis=3.0)

    assert result.status == "indeterminate"
    assert result.value is None
    assert "分母非正" in (result.reason or "")


def test_psr_rejects_illegal_input() -> None:
    with pytest.raises(ValueError):
        psr(np.ones((10, 2)))
    with pytest.raises(ValueError):
        psr(np.array(["a", "b"]))


def test_dsr_not_looser_as_trial_count_grows() -> None:
    values = _returns()

    first = dsr(values, n_trials=10, assumed_trial_sharpe_std=0.05)
    second = dsr(values, n_trials=100, assumed_trial_sharpe_std=0.05)
    third = dsr(values, n_trials=1000, assumed_trial_sharpe_std=0.05)

    assert first.status == second.status == third.status == "ok"
    assert first.value >= second.value >= third.value
    expected = [float(expected_max_sharpe(n, 0.05)) for n in (10, 100, 1000)]
    assert expected == sorted(expected)


def test_dsr_reports_correlated_effective_trials_conservatively() -> None:
    values = _returns()
    rng = np.random.default_rng(11)
    common = rng.normal(0, 0.01, len(values))
    trial_returns = pd.DataFrame(
        {
            f"trial_{index}": 0.9 * common + 0.1 * rng.normal(0, 0.01, len(values))
            for index in range(10)
        }
    )
    trial_sharpes = [sample_sharpe(trial_returns[column]) for column in trial_returns.columns]
    sharpes = [value for value in trial_sharpes if value is not None]

    result = dsr(values, sharpes, trial_returns=trial_returns)

    assert result.status == "ok"
    assert result.details["n_trials"] == 10
    assert result.details["n_eff"] < 10
    assert result.value <= result.details["dsr_n_eff"]


def test_pbo_stable_strategy_is_not_overfit() -> None:
    rng = np.random.default_rng(3)
    index = pd.bdate_range("2021-01-01", periods=240)
    stable = 0.002 + rng.normal(0, 1e-5, size=len(index))
    noise = rng.normal(0, 0.01, size=(len(index), 3))
    returns = pd.DataFrame(
        np.column_stack([stable, noise]),
        index=index,
        columns=["stable", "n1", "n2", "n3"],
    )

    result = pbo(returns, n_blocks=4)

    assert result.status == "ok"
    assert result.value == 0.0
    assert result.details["combinations"] == 6
    assert result.details["blocks"] == 4


def test_pbo_rejects_insufficient_candidates() -> None:
    result = pbo(pd.DataFrame({"only": np.zeros(100)}))

    assert result.status == "indeterminate"
    assert result.value is None


def test_label_permutation_detects_aligned_signal() -> None:
    rng = np.random.default_rng(5)
    index = pd.bdate_range("2022-01-03", periods=200)
    forward = pd.DataFrame(
        rng.normal(0, 0.01, size=(len(index), 5)),
        index=index,
        columns=[f"s{number}" for number in range(5)],
    )
    forward["s0"] = 0.002 + rng.normal(0, 0.01, size=len(index))
    weights = pd.DataFrame(0.0, index=index, columns=forward.columns)
    weights["s0"] = 1.0
    strategy_returns = (weights * forward).sum(axis=1)

    result = permutation_test(
        strategy_returns,
        weights,
        forward,
        n_permutations=50,
        seed=9,
        mode="labels",
    )

    assert result.status == "ok"
    assert result.value is not None and result.value <= 0.05
    assert result.details["null_returns"].shape == (len(index), 50)


def test_block_permutation_runs_and_reports_p_value() -> None:
    values = pd.Series(_returns(size=300))

    result = permutation_test(values, n_permutations=40, seed=3, mode="blocks", block_size=5)

    assert result.status == "ok"
    assert result.value is not None and 0.0 < result.value <= 1.0
    assert len(result.details["null_sharpes"]) == 40
