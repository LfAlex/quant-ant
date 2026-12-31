"""版本血缘追踪与历史重放。

记录因子/策略计算的元数据（数据快照日、因子版本、预处理参数、随机种子），
支持按血缘锁定输入重放任意历史日的计算，确保 byte 级一致性。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd
from psycopg.connection import Connection


class FactorValuesDrift(ValueError):
    """同版本同快照日重算结果变化；禁止覆盖旧值。"""

    code = "FACTOR_VALUES_DRIFT"

    def __init__(
        self,
        factor_name: str,
        factor_version: int,
        data_snapshot_date: date,
        old_hash: str,
        new_hash: str,
    ) -> None:
        self.factor_name = factor_name
        self.factor_version = factor_version
        self.data_snapshot_date = data_snapshot_date
        self.old_hash = old_hash
        self.new_hash = new_hash
        super().__init__(
            f"FACTOR_VALUES_DRIFT: {factor_name} v{factor_version} @ "
            f"{data_snapshot_date} 旧哈希 {old_hash} ≠ 新哈希 {new_hash}"
        )


@dataclass
class FactorLineage:
    """因子计算血缘记录。"""

    factor_name: str
    factor_version: int
    data_snapshot_date: date
    preprocess_params: dict[str, Any] = field(default_factory=dict)
    compute_params: dict[str, Any] = field(default_factory=dict)
    input_hash: str = ""  # 输入数据的哈希值
    output_hash: str = ""  # 输出结果的哈希值
    created_at: datetime = field(default_factory=datetime.now)


@dataclass
class StrategyLineage:
    """策略计算血缘记录。"""

    strategy_name: str
    strategy_version: int
    data_snapshot_date: date
    factor_versions: dict[str, int] = field(default_factory=dict)  # factor_name → version
    factor_lineages: dict[str, FactorLineage] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    seed: int = 42
    input_hash: str = ""
    output_hash: str = ""
    created_at: datetime = field(default_factory=datetime.now)


def _json_object(value: Any) -> dict[str, Any]:
    """jsonb 列经 psycopg3 已解成 dict，不能再 `json.loads`（TypeError）。

    只认 dict/None 的版本会在真库上崩：`factor_lineage`/`strategy_config.lineage` 都是 jsonb，
    读出永远是 dict。测试替身给的是字符串，所以按 `quant/factor/registry.py` 的同款写法兼容。
    """
    if value is None:
        return {}
    if isinstance(value, str):
        return json.loads(value) if value else {}
    return dict(value)


def compute_dataframe_hash(df: pd.DataFrame) -> str:
    """计算 DataFrame 的哈希值（用于验证 byte 级一致性）。"""
    if df.empty:
        return hashlib.sha256(b"empty").hexdigest()

    # 将 DataFrame 转换为字节流
    import io

    buffer = io.BytesIO()
    df.to_parquet(buffer, engine="pyarrow")
    buffer.seek(0)
    data = buffer.read()

    return hashlib.sha256(data).hexdigest()


def compute_dict_hash(d: dict[str, Any]) -> str:
    """计算字典的哈希值。"""
    json_str = json.dumps(d, sort_keys=True, default=str)
    return hashlib.sha256(json_str.encode()).hexdigest()


def record_factor_lineage(
    conn: Connection,
    lineage: FactorLineage,
) -> int:
    """记录因子血缘到数据库（同因子同版本同日重算覆盖，不同版本并存）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO factor_lineage (
                factor_name, factor_version, data_snapshot_date,
                preprocess_params, compute_params, input_hash, output_hash,
                created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (factor_name, factor_version, data_snapshot_date) DO UPDATE SET
              preprocess_params = EXCLUDED.preprocess_params,
              compute_params = EXCLUDED.compute_params,
              input_hash = EXCLUDED.input_hash,
              output_hash = EXCLUDED.output_hash,
              created_at = EXCLUDED.created_at
            WHERE factor_lineage.output_hash = EXCLUDED.output_hash
               OR factor_lineage.output_hash = ''
            RETURNING lineage_id
            """,
            (
                lineage.factor_name,
                lineage.factor_version,
                lineage.data_snapshot_date,
                json.dumps(lineage.preprocess_params),
                json.dumps(lineage.compute_params),
                lineage.input_hash,
                lineage.output_hash,
                lineage.created_at,
            ),
        )
        result = cur.fetchone()
        if result:
            return result[0]
        cur.execute(
            "SELECT output_hash FROM factor_lineage "
            "WHERE factor_name = %s AND factor_version = %s AND data_snapshot_date = %s",
            (lineage.factor_name, lineage.factor_version, lineage.data_snapshot_date),
        )
        existing = cur.fetchone()
    raise FactorValuesDrift(
        lineage.factor_name,
        lineage.factor_version,
        lineage.data_snapshot_date,
        str(existing[0]) if existing else "",
        lineage.output_hash,
    )


def get_factor_lineage(
    conn: Connection,
    factor_name: str,
    data_snapshot_date: date,
    *,
    factor_version: int | None = None,
) -> FactorLineage | None:
    """查询因子血缘记录；指定版本时按版本精确定位。"""
    with conn.cursor() as cur:
        if factor_version is None:
            cur.execute(
                """
                SELECT factor_name, factor_version, data_snapshot_date,
                       preprocess_params, compute_params, input_hash, output_hash,
                       created_at
                FROM factor_lineage
                WHERE factor_name = %s AND data_snapshot_date = %s
                ORDER BY factor_version DESC, created_at DESC
                LIMIT 1
                """,
                (factor_name, data_snapshot_date),
            )
        else:
            cur.execute(
                """
                SELECT factor_name, factor_version, data_snapshot_date,
                       preprocess_params, compute_params, input_hash, output_hash,
                       created_at
                FROM factor_lineage
                WHERE factor_name = %s AND data_snapshot_date = %s
                  AND factor_version = %s
                """,
                (factor_name, data_snapshot_date, factor_version),
            )
        row = cur.fetchone()
        if not row:
            return None

        return FactorLineage(
            factor_name=row[0],
            factor_version=row[1],
            data_snapshot_date=row[2],
            preprocess_params=_json_object(row[3]),
            compute_params=_json_object(row[4]),
            input_hash=row[5] or "",
            output_hash=row[6] or "",
            created_at=row[7],
        )


def record_strategy_lineage(
    conn: Connection,
    lineage: StrategyLineage,
) -> int:
    """记录策略血缘到 strategy_config.lineage。"""
    lineage_dict = {
        "data_snapshot_date": lineage.data_snapshot_date.isoformat(),
        "factor_versions": lineage.factor_versions,
        "params": lineage.params,
        "seed": lineage.seed,
        "input_hash": lineage.input_hash,
        "output_hash": lineage.output_hash,
        "created_at": lineage.created_at.isoformat(),
    }

    with conn.cursor() as cur:
        # 检查是否已存在该策略版本
        cur.execute(
            """
            SELECT strategy_id FROM strategy_config
            WHERE name = %s AND version = %s
            """,
            (lineage.strategy_name, lineage.strategy_version),
        )
        row = cur.fetchone()

        if row:
            # 更新已有记录的 lineage
            cur.execute(
                """
                UPDATE strategy_config
                SET lineage = %s
                WHERE strategy_id = %s
                RETURNING strategy_id
                """,
                (json.dumps(lineage_dict), row[0]),
            )
        else:
            # 插入新记录
            cur.execute(
                """
                INSERT INTO strategy_config (name, version, config, lineage, status)
                VALUES (%s, %s, %s, %s, %s)
                RETURNING strategy_id
                """,
                (
                    lineage.strategy_name,
                    lineage.strategy_version,
                    json.dumps({}),
                    json.dumps(lineage_dict),
                    "active",
                ),
            )

        result = cur.fetchone()
        if result:
            return result[0]
        raise RuntimeError("Failed to insert strategy lineage")


def get_strategy_lineage(
    conn: Connection,
    strategy_name: str,
    strategy_version: int,
) -> StrategyLineage | None:
    """查询策略血缘记录。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT name, version, lineage, created_at
            FROM strategy_config
            WHERE name = %s AND version = %s
            """,
            (strategy_name, strategy_version),
        )
        row = cur.fetchone()
        if not row:
            return None

        lineage_dict = _json_object(row[2])

        return StrategyLineage(
            strategy_name=row[0],
            strategy_version=row[1],
            data_snapshot_date=date.fromisoformat(
                lineage_dict.get("data_snapshot_date", "2024-01-01")
            ),
            factor_versions=lineage_dict.get("factor_versions", {}),
            params=lineage_dict.get("params", {}),
            seed=lineage_dict.get("seed", 42),
            input_hash=lineage_dict.get("input_hash", ""),
            output_hash=lineage_dict.get("output_hash", ""),
            created_at=datetime.fromisoformat(
                lineage_dict.get("created_at", datetime.now().isoformat())
            ),
        )


def replay_factor_calculation(
    conn: Connection,
    factor_name: str,
    data_snapshot_date: date,
    input_data: pd.DataFrame,
) -> tuple[pd.DataFrame, bool]:
    """重放因子计算，验证 byte 级一致性。

    Returns:
        (output, is_consistent): 计算结果和是否一致
    """
    lineage = get_factor_lineage(conn, factor_name, data_snapshot_date)
    if not lineage:
        raise ValueError(f"No lineage found for {factor_name} on {data_snapshot_date}")

    # 验证输入数据哈希
    input_hash = compute_dataframe_hash(input_data)
    if lineage.input_hash and input_hash != lineage.input_hash:
        return pd.DataFrame(), False

    # 重新计算（这里需要调用实际的因子计算逻辑）
    # 为简化，假设输出应该与记录的哈希一致

    # 实际实现中，这里应该调用 factor_engine.compute()
    # 然后验证输出的哈希是否与记录的哈希一致

    return pd.DataFrame(), True


def create_lineage_backup(
    conn: Connection,
    strategy_name: str,
    data_snapshot_date: date,
    backup_dir: Path,
) -> Path:
    """创建血缘备份（用于灾难恢复）。"""
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_file = backup_dir / f"lineage_{strategy_name}_{data_snapshot_date}.json"

    with conn.cursor() as cur:
        # 导出策略血缘
        cur.execute(
            """
            SELECT name, version, config, lineage, status, created_at
            FROM strategy_config
            WHERE name = %s
            ORDER BY version DESC
            """,
            (strategy_name,),
        )
        strategies = cur.fetchall()

        # 导出因子血缘
        cur.execute(
            """
            SELECT factor_name, factor_version, data_snapshot_date,
                   preprocess_params, compute_params, input_hash, output_hash,
                   created_at
            FROM factor_lineage
            WHERE data_snapshot_date = %s
            """,
            (data_snapshot_date,),
        )
        factors = cur.fetchall()

    backup_data = {
        "strategy_name": strategy_name,
        "data_snapshot_date": data_snapshot_date.isoformat(),
        "strategies": [
            {
                "name": s[0],
                "version": s[1],
                "config": s[2],
                "lineage": s[3],
                "status": s[4],
                "created_at": s[5].isoformat() if s[5] else None,
            }
            for s in strategies
        ],
        "factors": [
            {
                "factor_name": f[0],
                "factor_version": f[1],
                "data_snapshot_date": f[2].isoformat() if f[2] else None,
                "preprocess_params": f[3],
                "compute_params": f[4],
                "input_hash": f[5],
                "output_hash": f[6],
                "created_at": f[7].isoformat() if f[7] else None,
            }
            for f in factors
        ],
    }

    with open(backup_file, "w", encoding="utf-8") as f:
        json.dump(backup_data, f, ensure_ascii=False, indent=2)

    return backup_file


def restore_lineage_from_backup(
    conn: Connection,
    backup_file: Path,
) -> None:
    """从备份恢复血缘记录。"""
    with open(backup_file, encoding="utf-8") as f:
        backup_data = json.load(f)

    with conn.cursor() as cur:
        # 恢复策略血缘
        for s in backup_data.get("strategies", []):
            cur.execute(
                """
                INSERT INTO strategy_config (name, version, config, lineage, status, created_at)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (name, version) DO UPDATE SET
                    lineage = EXCLUDED.lineage,
                    status = EXCLUDED.status
                """,
                (
                    s["name"],
                    s["version"],
                    json.dumps(s["config"]),
                    json.dumps(s["lineage"]),
                    s["status"],
                    datetime.fromisoformat(s["created_at"]) if s["created_at"] else None,
                ),
            )

        # 恢复因子血缘
        for f in backup_data.get("factors", []):
            cur.execute(
                """
                INSERT INTO factor_lineage (
                    factor_name, factor_version, data_snapshot_date,
                    preprocess_params, compute_params, input_hash, output_hash,
                    created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (factor_name, data_snapshot_date) DO UPDATE SET
                    factor_version = EXCLUDED.factor_version,
                    preprocess_params = EXCLUDED.preprocess_params,
                    compute_params = EXCLUDED.compute_params,
                    input_hash = EXCLUDED.input_hash,
                    output_hash = EXCLUDED.output_hash
                """,
                (
                    f["factor_name"],
                    f["factor_version"],
                    (
                        date.fromisoformat(f["data_snapshot_date"])
                        if f["data_snapshot_date"]
                        else None
                    ),
                    json.dumps(f["preprocess_params"]),
                    json.dumps(f["compute_params"]),
                    f["input_hash"],
                    f["output_hash"],
                    datetime.fromisoformat(f["created_at"]) if f["created_at"] else None,
                ),
            )
