"""Versioned immutable risk artifacts stored beneath the local data root."""

import json
from datetime import date
from hashlib import sha256
from pathlib import Path

import pandas as pd
from psycopg import Connection
from psycopg.rows import dict_row

from quant.risk.model import Corrections, RiskEstimate


def _write(root: Path, payload: dict) -> tuple[str, str]:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    digest = sha256(data).hexdigest()
    path = root / "risk" / (digest + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as output:
            output.write(data)
    except FileExistsError:
        if path.read_bytes() != data:
            raise ValueError("风险产物与哈希不符") from None
    return str(path.relative_to(root)), digest


def save(
    conn: Connection,
    root: Path,
    model: RiskEstimate,
    day: date,
    style: str,
    industry: str,
    actor: str,
    *,
    half_life: int = 90,
    bias: float | None = None,
) -> int:
    exposure, exposure_hash = _write(
        root, {"design": model.design.to_dict("split"), "imputed": model.imputed.to_dict("split")}
    )
    covariance, cov_hash = _write(
        root, {"covariance": model.covariance.to_dict("split"), "specific": model.specific.tolist()}
    )
    options = model.corrections
    with conn.transaction():
        row = conn.execute(
            """INSERT INTO risk_model_version(effective_date,style_def_version,
            industry_map_version,halflife_days,use_newey_west,use_eigen_adjust,use_bayes_shrink,
            use_vol_regime,status,bias_stat,created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING version_id""",
            (
                day,
                style,
                industry,
                half_life,
                options.newey_west,
                options.eigen_adjust,
                options.bayes_shrink,
                options.vol_regime,
                "degraded" if model.degraded else "active",
                bias,
                actor,
            ),
        ).fetchone()
        assert row
        conn.execute(
            """INSERT INTO risk_model_artifact(version_id,trade_date,exposure_uri,cov_uri,
            exposure_hash,cov_hash,n_stock) VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (row[0], day, exposure, covariance, exposure_hash, cov_hash, len(model.design)),
        )
        return int(row[0])


def load(conn: Connection, root: Path, version: int, as_of: date) -> RiskEstimate:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """SELECT v.*,a.exposure_hash,a.cov_hash FROM risk_model_version v
            JOIN risk_model_artifact a ON v.version_id=a.version_id
            AND a.trade_date=v.effective_date
            WHERE v.version_id=%s AND v.effective_date<=%s AND v.status<>'retired'""",
            (version, as_of),
        )
        row = cursor.fetchone()
    if not row:
        raise ValueError("风险版本不存在或尚不可见")

    def read(digest: str) -> dict:
        if len(digest) != 64 or not all(char in "0123456789abcdef" for char in digest):
            raise ValueError("风险产物哈希无效")
        data = (root / "risk" / (digest + ".json")).read_bytes()
        if sha256(data).hexdigest() != digest:
            raise ValueError("风险产物哈希不匹配")
        return json.loads(data)

    exposure = read(row["exposure_hash"])
    risk = read(row["cov_hash"])
    design = pd.DataFrame(**exposure["design"])
    return RiskEstimate(
        design,
        pd.DataFrame(**risk["covariance"]),
        pd.Series(risk["specific"], index=design.index),
        pd.DataFrame(**exposure["imputed"]),
        row["status"] == "degraded",
        Corrections(
            row["use_newey_west"],
            row["use_eigen_adjust"],
            row["use_bayes_shrink"],
            row["use_vol_regime"],
        ),
    )
