"""在测试库里直接构造成功且获批的标定运行（含样条诊断）。"""
import numpy as np
from uuid import uuid4

from psycopg.types.json import Jsonb

from src.database import pool
from src.domain import algorithm
from src.domain.contract import Parameters
from src.enums import RunState, Verdict


def make_rows(seed=0):
    """覆盖全角域的平滑观测，保证样条满秩且 holdout 指标达标。"""
    rng = np.random.default_rng(42 + seed)
    rows = []
    angles = np.linspace(0.0, 88.0, 60)
    for index, angle in enumerate(angles):
        luminance = np.clip(35.0 + 0.6 * angle + 4.0 * np.sin(angle / 12.0) + rng.normal(0, 0.2), 0, 120)
        rows.append({
            "id": f"obs-{seed}-{index:03d}",
            "angle_deg": round(float(angle), 4),
            "luminance_cd_m2": round(float(luminance), 4),
            "sector": int(index % 4),
        })
    return rows


def insert_approved_run(actor_id, knots=7, seed=0, approved=True):
    rows = make_rows(seed)
    result = algorithm.evaluate(rows, Parameters(knots=knots))
    report = {
        "dataset_sha256": "0" * 64,
        "observations": len(rows),
        "metrics": result["metrics"],
        "diagnostics": result["diagnostics"],
        "handoff": {"eligible": True},
        "artifact": {"columns": ["id"], "records": []},
    }
    run_id, dataset_id = uuid4(), uuid4()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO datasets(id, name, checksum, rows, row_count, created_by) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (dataset_id, f"ds-{seed}-{uuid4().hex[:8]}", "a" * 64, Jsonb(rows), len(rows), actor_id),
        )
        conn.execute(
            """INSERT INTO runs(id, dataset_id, created_by, state, parameters, attempts,
            report, finished_at) VALUES (%s,%s,%s,%s,%s,%s,%s, now())""",
            (run_id, dataset_id, actor_id, RunState.SUCCEEDED,
             Jsonb(Parameters(knots=knots).model_dump()), 1, Jsonb(report)),
        )
        if approved:
            conn.execute(
                "INSERT INTO reviews(run_id, reviewer_id, verdict, note) VALUES (%s,%s,%s,%s)",
                (run_id, actor_id, Verdict.APPROVE, "integration test approval note"),
            )
    return run_id, report
