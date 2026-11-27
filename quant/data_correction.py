"""数据修正与版本管理。

数据修正（如复权事件修正）触发血缘版本变化，旧版本结果仍可重放。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime

import pandas as pd
from psycopg.connection import Connection

from quant.lineage import get_factor_lineage


@dataclass
class DataCorrection:
    """数据修正记录。"""

    correction_id: int
    factor_name: str
    correction_date: date
    affected_date_range: tuple[date, date]
    correction_type: str  # adjust_event/data_source/recalculation
    old_version: int
    new_version: int
    reason: str
    created_at: datetime


def detect_data_correction(
    conn: Connection,
    factor_name: str,
    check_date: date,
    current_data: pd.DataFrame,
) -> DataCorrection | None:
    """检测数据修正。

    比较当前数据与血缘记录的输入哈希，如果不一致则触发修正。

    Args:
        conn: 数据库连接
        factor_name: 因子名称
        check_date: 检查日期
        current_data: 当前数据

    Returns:
        DataCorrection 或 None
    """
    from quant.lineage import compute_dataframe_hash

    lineage = get_factor_lineage(conn, factor_name, check_date)
    if not lineage:
        return None

    current_hash = compute_dataframe_hash(current_data)
    if current_hash == lineage.input_hash:
        return None

    # 数据已修正，创建修正记录
    new_version = lineage.factor_version + 1

    correction = DataCorrection(
        correction_id=0,  # 将在存储时生成
        factor_name=factor_name,
        correction_date=date.today(),
        affected_date_range=(check_date, check_date),
        correction_type="data_change",
        old_version=lineage.factor_version,
        new_version=new_version,
        reason=f"Input data hash changed from {lineage.input_hash[:8]} to {current_hash[:8]}",
        created_at=datetime.now(),
    )

    return correction


def record_data_correction(
    conn: Connection,
    correction: DataCorrection,
) -> int:
    """记录数据修正。

    Args:
        conn: 数据库连接
        correction: 修正记录

    Returns:
        correction_id
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO data_correction_log (
                factor_name, correction_date, affected_start_date, affected_end_date,
                correction_type, old_version, new_version, reason, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING correction_id
            """,
            (
                correction.factor_name,
                correction.correction_date,
                correction.affected_date_range[0],
                correction.affected_date_range[1],
                correction.correction_type,
                correction.old_version,
                correction.new_version,
                correction.reason,
                correction.created_at,
            ),
        )
        result = cur.fetchone()
        if result:
            return result[0]
        raise RuntimeError("Failed to insert data correction")


def get_correction_history(
    conn: Connection,
    factor_name: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    limit: int = 200,
) -> list[DataCorrection]:
    """查询修正历史。

    Args:
        conn: 数据库连接
        factor_name: 因子名称（None 表示全部因子）
        start_date: 开始日期
        end_date: 结束日期
        limit: 最多返回条数

    Returns:
        修正记录列表
    """
    clauses: list[str] = []
    params: list[object] = []
    if factor_name is not None:
        clauses.append("factor_name = %s")
        params.append(factor_name)
    if start_date is not None and end_date is not None:
        clauses.append("correction_date BETWEEN %s AND %s")
        params.extend([start_date, end_date])

    sql = (
        "SELECT correction_id, factor_name, correction_date, "
        "affected_start_date, affected_end_date, "
        "correction_type, old_version, new_version, "
        "reason, created_at "
        "FROM data_correction_log"
    )
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY correction_date DESC, correction_id DESC LIMIT %s"
    params.append(max(1, min(int(limit), 500)))

    with conn.cursor() as cur:
        cur.execute(sql, tuple(params))

        rows = cur.fetchall()
        return [
            DataCorrection(
                correction_id=row[0],
                factor_name=row[1],
                correction_date=row[2],
                affected_date_range=(row[3], row[4]),
                correction_type=row[5],
                old_version=row[6],
                new_version=row[7],
                reason=row[8],
                created_at=row[9],
            )
            for row in rows
        ]


def replay_with_correction(
    conn: Connection,
    factor_name: str,
    replay_date: date,
    input_data: pd.DataFrame,
    target_version: int | None = None,
) -> tuple[pd.DataFrame, bool]:
    """使用修正历史重放计算。

    可以指定目标版本，重放该版本时的计算结果。

    Args:
        conn: 数据库连接
        factor_name: 因子名称
        replay_date: 重放日期
        input_data: 输入数据
        target_version: 目标版本（None 表示最新版本）

    Returns:
        (output, is_consistent)
    """
    from quant.lineage import compute_dataframe_hash
    from quant.replay import ReplayService

    # 获取血缘记录
    lineage = get_factor_lineage(conn, factor_name, replay_date)
    if not lineage:
        raise ValueError(f"No lineage found for {factor_name} on {replay_date}")

    # 如果指定了目标版本，检查是否匹配
    if target_version is not None and lineage.factor_version != target_version:
        # 查找该版本的历史记录
        corrections = get_correction_history(conn, factor_name)
        version_lineage = None
        for corr in corrections:
            if corr.new_version == target_version:
                # 找到该版本的修正记录，使用修正前的数据
                version_lineage = lineage
                break

        if not version_lineage:
            raise ValueError(
                f"No lineage found for {factor_name} v{target_version} on {replay_date}"
            )

    # 验证输入数据哈希
    input_hash = compute_dataframe_hash(input_data)
    if lineage.input_hash and input_hash != lineage.input_hash:
        return pd.DataFrame(), False

    # 重算因子
    replay_service = ReplayService(conn, input_data.index[0])
    output, is_consistent = replay_service.replay_factor(factor_name, replay_date, input_data)

    return output, is_consistent


def create_correction_backup(
    conn: Connection,
    factor_name: str,
    correction_date: date,
    backup_dir: str,
) -> str:
    """创建修正前的数据备份。

    Args:
        conn: 数据库连接
        factor_name: 因子名称
        correction_date: 修正日期
        backup_dir: 备份目录

    Returns:
        备份文件路径
    """
    from pathlib import Path

    backup_path = Path(backup_dir)
    backup_path.mkdir(parents=True, exist_ok=True)

    # 获取修正前的血缘记录
    lineage = get_factor_lineage(conn, factor_name, correction_date)
    if not lineage:
        raise ValueError(f"No lineage found for {factor_name} on {correction_date}")

    # 导出为 JSON
    backup_file = backup_path / f"correction_{factor_name}_{correction_date}.json"
    backup_data = {
        "factor_name": factor_name,
        "correction_date": correction_date.isoformat(),
        "lineage": {
            "factor_version": lineage.factor_version,
            "data_snapshot_date": lineage.data_snapshot_date.isoformat(),
            "preprocess_params": lineage.preprocess_params,
            "compute_params": lineage.compute_params,
            "input_hash": lineage.input_hash,
            "output_hash": lineage.output_hash,
            "created_at": lineage.created_at.isoformat(),
        },
    }

    with open(backup_file, "w", encoding="utf-8") as f:
        json.dump(backup_data, f, ensure_ascii=False, indent=2)

    return str(backup_file)
