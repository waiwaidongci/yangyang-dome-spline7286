"""连排节目单、幕级定角账与曲线快照的查询。"""
from psycopg.types.json import Jsonb

from src.domain.sequencing import Curve


SUMMARY_COLS = "id, name, active_curve_run_id, start_angle, summary, created_by, created_at, updated_at"


def create(conn, seq_id, name, start_angle, active_curve_run_id, actor_id):
    return conn.execute(
        """INSERT INTO sequences(id, name, active_curve_run_id, start_angle, created_by)
        VALUES (%s,%s,%s,%s,%s) RETURNING *""",
        (seq_id, name, active_curve_run_id, start_angle, actor_id),
    ).fetchone()


def list_page(conn, limit, offset):
    return conn.execute(
        f"SELECT {SUMMARY_COLS} FROM sequences ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def retrieve(conn, seq_id, lock=False):
    statement = "SELECT * FROM sequences WHERE id=%s FOR UPDATE" if lock else "SELECT * FROM sequences WHERE id=%s"
    return conn.execute(statement, (seq_id,)).fetchone()


def by_name(conn, name):
    return conn.execute("SELECT * FROM sequences WHERE name=%s", (name,)).fetchone()


def save_plan(conn, seq_id, plan, summary):
    conn.execute(
        "UPDATE sequences SET plan=%s, summary=%s, updated_at=now() WHERE id=%s",
        (Jsonb(plan), Jsonb(summary), seq_id),
    )


def add_acts(conn, seq_id, acts):
    for act in acts:
        conn.execute(
            """INSERT INTO sequence_acts(sequence_id, sequence, target_cd_m2, step_limit_deg)
            VALUES (%s,%s,%s,%s)""",
            (seq_id, act["sequence"], act["target_cd_m2"], act["step_limit_deg"]),
        )


def list_acts(conn, seq_id, lock=False):
    clause = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT * FROM sequence_acts WHERE sequence_id=%s ORDER BY sequence{clause}", (seq_id,),
    ).fetchall()


def get_act(conn, seq_id, sequence, lock=True):
    clause = " FOR UPDATE" if lock else ""
    return conn.execute(
        f"SELECT * FROM sequence_acts WHERE sequence_id=%s AND sequence=%s{clause}",
        (seq_id, sequence),
    ).fetchone()


def fix_act(conn, seq_id, sequence, fixed_angle, fixed_curve_run_id,
            received_curve_run_id, request_key, claimed_at):
    """只对未定角幕生效；已入账时不改写，返回 None 交由服务层判定。"""
    effective_at = claimed_at or None
    return conn.execute(
        """UPDATE sequence_acts SET fixed_angle=%s, fixed_curve_run_id=%s,
        fixed_at=COALESCE(%s, now()), claimed_at=%s,
        received_curve_run_id=%s, request_key=%s
        WHERE sequence_id=%s AND sequence=%s AND fixed_angle IS NULL
        RETURNING *""",
        (fixed_angle, fixed_curve_run_id, effective_at, effective_at,
         received_curve_run_id, request_key, seq_id, sequence),
    ).fetchone()


def set_active_curve(conn, seq_id, run_id):
    conn.execute(
        "UPDATE sequences SET active_curve_run_id=%s, updated_at=now() WHERE id=%s",
        (run_id, seq_id),
    )


def attach_curve(conn, seq_id, run_id, report):
    diagnostics = report["diagnostics"]
    knots = diagnostics["knots"]
    degree = diagnostics.get("degree", 3)
    # 固定边界样条的有效角域是 [knots[degree], knots[-degree-1]]。
    domain_left, domain_right = float(knots[degree]), float(knots[-degree - 1])
    conn.execute(
        """INSERT INTO sequence_curves(sequence_id, run_id, degree, knots, coefficients,
        domain_left, domain_right)
        VALUES (%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (sequence_id, run_id) DO NOTHING""",
        (
            seq_id, run_id, degree, Jsonb(knots),
            Jsonb(diagnostics["spline_coefficients"]), domain_left, domain_right,
        ),
    )


def list_curves(conn, seq_id):
    return conn.execute(
        "SELECT * FROM sequence_curves WHERE sequence_id=%s ORDER BY captured_at", (seq_id,),
    ).fetchall()


def get_curve(conn, seq_id, run_id):
    return conn.execute(
        "SELECT * FROM sequence_curves WHERE sequence_id=%s AND run_id=%s", (seq_id, run_id),
    ).fetchone()


def load_curve_objects(conn, seq_id):
    """把节目单名下的曲线快照还原成 domain Curve 对象。"""
    return {
        str(row["run_id"]): Curve(
            str(row["run_id"]), row["knots"], row["coefficients"], row["degree"],
        )
        for row in list_curves(conn, seq_id)
    }
