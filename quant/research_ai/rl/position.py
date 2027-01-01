"""Offline position policy with chronological validation and bounded actions."""

from collections.abc import Callable
from hashlib import sha256

import numpy as np
import pandas as pd
from psycopg import Connection
from psycopg.types.json import Jsonb

from quant.research_ai.orchestrator import reserve_budget


def rolling_state(frame: pd.DataFrame, window: int = 60) -> pd.DataFrame:
    if not frame.index.is_monotonic_increasing or frame.index.has_duplicates or window < 2:
        raise ValueError("时间轴或滚动窗口无效")
    past = frame.shift(1).rolling(window)
    return (frame - past.mean()) / past.std().replace(0, 1)


def check_state(raw: pd.DataFrame, state: pd.DataFrame, window: int = 60) -> None:
    expected = rolling_state(raw, window)
    if (
        not expected.index.equals(state.index)
        or not expected.columns.equals(state.columns)
        or not np.allclose(expected.to_numpy(), state.to_numpy(), equal_nan=True)
    ):
        raise ValueError("STATE_LEAKAGE")


def split(count: int, purge: int, embargo: int) -> tuple[slice, slice, slice]:
    first, second = int(count * 0.6), int(count * 0.8)
    if min(purge, embargo) < 1 or second - first <= purge + embargo or count - second <= embargo:
        raise ValueError("时间切分样本不足")
    return (
        slice(0, first - purge),
        slice(first + embargo, second - purge),
        slice(second + embargo, count),
    )


def actions(state: np.ndarray, coefficients: np.ndarray, cap: float = 0.1) -> np.ndarray:
    if not 0 < cap <= 1 or not np.isfinite(state).all() or not np.isfinite(coefficients).all():
        raise ValueError("无效状态或动作限制")
    target = np.clip(state @ coefficients, 0, 1)
    output = []
    previous = 0.0
    for value in target:
        previous += float(np.clip(0.5 * (value - previous), -cap, cap))
        output.append(previous)
    return np.asarray(output)


def reward(net_return: float, turnover: float, drawdown: float, benchmark: float) -> float:
    return (
        net_return
        - 0.001 * abs(turnover)
        - 0.1 * abs(drawdown)
        - 0.05 * abs(net_return - benchmark)
    )


def train(
    conn: Connection,
    campaign_id: int,
    snapshot_id: int,
    raw: pd.DataFrame,
    behavior: pd.Series,
    simulate: Callable[[pd.Series], float],
    *,
    seed: int = 42,
    episodes: int = 20,
) -> dict:
    if not 20 <= raw.shape[1] <= 50 or not 1 <= episodes <= 1000:
        raise ValueError("状态维度或训练次数无效")
    if not conn.execute(
        "SELECT 1 FROM research_snapshot WHERE campaign_id=%s AND snapshot_id=%s",
        (campaign_id, snapshot_id),
    ).fetchone():
        raise ValueError("快照不属于该项目")
    frame = rolling_state(raw).iloc[60:]
    target = behavior.reindex(frame.index).to_numpy(dtype=float)
    if not np.isfinite(target).all() or (target < 0).any() or (target > 1).any():
        raise ValueError("行为仓位无效")
    matrix = np.column_stack([np.ones(len(frame)), frame.to_numpy(dtype=float)])
    training, validation, testing = split(len(frame), 5, 5)
    clone = np.linalg.lstsq(matrix[training], target[training], rcond=None)[0]
    actual = target[validation]
    error = matrix[validation] @ clone - actual
    r2 = float(1 - np.mean(error**2) / max(float(actual.var()), 1e-12))
    rng = np.random.default_rng(seed)
    best = clone
    score = -np.inf
    with conn.transaction():
        reserve_budget(conn, campaign_id, {"trials": float(episodes)})
        for step in range(episodes):
            candidate = best if step == 0 else best + rng.normal(0, 0.01, len(best))
            value = simulate(
                pd.Series(actions(matrix[training], candidate), index=frame.index[training])
            )
            if not np.isfinite(value):
                raise ValueError("训练奖励无效")
            if value > score:
                best, score = candidate, value
        shadow = pd.Series(actions(matrix[testing], best), index=frame.index[testing])
        result = {
            "snapshot_id": snapshot_id,
            "bc_r2": r2,
            "eff_trials": episodes,
            "status": "observing" if r2 < 0.3 else "done",
            "publishable": False,
            "notice": "多重检验口径不完全适用，按评估次数近似",
            "coefficients": best.tolist(),
            "features": list(raw.columns),
            "test_reward": simulate(shadow),
        }
        conn.execute(
            """INSERT INTO rl_training_run(campaign_id,algo,env_version,reward_spec,state_dim,
            action_dim,seed,n_episode,n_step,eff_trials,checkpoint_hash,bc_r2,status,finished_at)
            VALUES (%s,'linear_search','shadow-v1',%s,%s,1,%s,%s,%s,%s,%s,%s,%s,now())""",
            (
                campaign_id,
                Jsonb(result),
                raw.shape[1],
                seed,
                episodes,
                episodes * len(matrix[training]),
                episodes,
                sha256(best.tobytes()).hexdigest(),
                max(-99, r2),
                result["status"],
            ),
        )
    return result
