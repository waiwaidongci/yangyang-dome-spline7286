"""连排求角服务层：编排曲线快照、定角账与分段规划。

关键不变量：

* 只有审核通过且带样条诊断的运行才能作为获批曲线。
* 节目单引用过的曲线都在 sequence_curves 留快照，断网后仍可回读复算。
* 定角一旦入账不可改写；重试不重复定幕，乱序补回按原领角记录入账后再重排相邻段。
"""
from uuid import uuid4

from psycopg.errors import UniqueViolation

from src.database import pool
from src.domain import sequencing
from src.enums import RunState, Verdict
from src.errors import Problem
from src.models import audit, runs, sequences as seq_model
from src.schemas.sequences import FixInput, SequenceInput, SwitchCurveInput


def _approved_run(conn, run_id):
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Calibration run was not found.")
    if run["state"] != RunState.SUCCEEDED:
        raise Problem(409, "run_not_complete", "Only a successful run can provide a curve.")
    review = conn.execute("SELECT verdict FROM reviews WHERE run_id=%s", (run_id,)).fetchone()
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "curve_not_approved", "Only an approved run can provide a curve.")
    report = run["report"]
    diagnostics = report.get("diagnostics") if report else None
    if not diagnostics or "knots" not in diagnostics or "spline_coefficients" not in diagnostics:
        raise Problem(409, "curve_unsupported", "The approved run has no spline diagnostics.")
    return run


def _build_acts(conn, seq_id):
    return [
        {
            "sequence": row["sequence"],
            "target": row["target_cd_m2"],
            "step_limit": row["step_limit_deg"],
            "fixed_angle": row["fixed_angle"],
            "fixed_curve_id": str(row["fixed_curve_run_id"]) if row["fixed_curve_run_id"] else None,
        }
        for row in seq_model.list_acts(conn, seq_id)
    ]


def _replan_locked(conn, sequence_row):
    """调用方需持有 sequences 行锁；就地重算 plan 与 summary。"""
    seq_id = sequence_row["id"]
    curves = seq_model.load_curve_objects(conn, seq_id)
    active_id = str(sequence_row["active_curve_run_id"])
    if active_id not in curves:
        raise Problem(409, "curve_snapshot_missing", "Active curve snapshot is unavailable.")
    acts = _build_acts(conn, seq_id)
    results = sequencing.plan_sequence(
        acts, curves, active_id, float(sequence_row["start_angle"]),
    )
    summary = sequencing.summarize(results)
    seq_model.save_plan(conn, seq_id, results, summary)
    return results, summary


def _detail(conn, sequence_row):
    acts = {row["sequence"]: row for row in seq_model.list_acts(conn, sequence_row["id"])}
    plan = []
    for entry in sequence_row["plan"]:
        stored = acts[entry["sequence"]]
        plan.append({
            "sequence": entry["sequence"],
            "target_cd_m2": stored["target_cd_m2"],
            "step_limit_deg": stored["step_limit_deg"],
            "angle": entry["angle"],
            "curve_run_id": entry["curve_id"],
            "status": entry["status"],
            "reason": entry["reason"],
            "segment_id": entry["segment_id"],
            "turn_delta": entry["turn_delta"],
            "within_limit": entry["within_limit"],
            "fixed_at": stored["fixed_at"],
            "claimed_at": stored["claimed_at"],
            "request_key": stored["request_key"],
        })
    return {
        "id": sequence_row["id"],
        "name": sequence_row["name"],
        "active_curve_run_id": sequence_row["active_curve_run_id"],
        "start_angle": sequence_row["start_angle"],
        "summary": sequence_row["summary"],
        "created_at": sequence_row["created_at"],
        "updated_at": sequence_row["updated_at"],
        "plan": plan,
    }


def create(data: SequenceInput, actor_id):
    ordered = sorted(data.acts, key=lambda act: act.sequence)
    if [act.sequence for act in ordered] != list(range(len(ordered))):
        raise Problem(422, "sequence_not_contiguous", "Act numbers must be contiguous from zero.")
    with pool.connection() as conn:
        if seq_model.by_name(conn, data.name) is not None:
            raise Problem(409, "sequence_name_taken", "A sequence with this name already exists.")
        run = _approved_run(conn, data.curve_run_id)
        seq_id = uuid4()
        seq_model.create(conn, seq_id, data.name, data.start_angle, run["id"], actor_id)
        seq_model.add_acts(conn, seq_id, [act.model_dump() for act in ordered])
        seq_model.attach_curve(conn, seq_id, run["id"], run["report"])
        sequence_row = seq_model.retrieve(conn, seq_id)
        _replan_locked(conn, sequence_row)
        audit.record(conn, actor_id, "sequence.created", seq_id, {
            "name": data.name, "curve_run_id": str(data.curve_run_id), "acts": len(ordered),
        })
        return _detail(conn, seq_model.retrieve(conn, seq_id))


def list_sequences(limit, offset):
    with pool.connection() as conn:
        return seq_model.list_page(conn, limit, offset)


def detail(seq_id):
    with pool.connection() as conn:
        sequence_row = seq_model.retrieve(conn, seq_id)
        if sequence_row is None:
            raise Problem(404, "sequence_missing", "Sequence was not found.")
        return _detail(conn, sequence_row)


def fix_act(seq_id, act_sequence, data: FixInput, request_key, actor_id):
    with pool.connection() as conn:
        # 锁住节目单，防止并发定角/换曲线交错。
        sequence_row = seq_model.retrieve(conn, seq_id, lock=True)
        if sequence_row is None:
            raise Problem(404, "sequence_missing", "Sequence was not found.")
        act = seq_model.get_act(conn, seq_id, act_sequence, lock=True)
        if act is None:
            raise Problem(404, "act_missing", "Act was not found.")

        # 幂等重试：同一领角键重复请求不重复定幕，按原记录回读。
        if act["request_key"] is not None and act["request_key"] == request_key:
            return _detail(conn, seq_model.retrieve(conn, seq_id))
        if act["fixed_angle"] is not None:
            raise Problem(409, "act_already_fixed",
                          "This act already has a fixed angle; fixed entries are immutable.")
        if request_key is None:
            raise Problem(422, "request_key_required",
                          "Fixing an angle requires an Idempotency-Key so retries do not double-book.")

        curve_run = _approved_run(conn, data.curve_run_id)
        received_run = curve_run
        if data.received_curve_run_id is not None and data.received_curve_run_id != data.curve_run_id:
            received_run = _approved_run(conn, data.received_curve_run_id)
        # 曲线快照可能是节目单首次见到的历史获批曲线，补存后即可回读复算。
        seq_model.attach_curve(conn, seq_id, curve_run["id"], curve_run["report"])
        seq_model.attach_curve(conn, seq_id, received_run["id"], received_run["report"])

        try:
            updated = seq_model.fix_act(
                conn, seq_id, act_sequence, data.angle_deg,
                curve_run["id"], received_run["id"], request_key, data.claimed_at,
            )
        except UniqueViolation:
            # 极端竞态下领角键唯一索引兜底：回滚后按既有记录回读。
            conn.rollback()
            return _detail(conn, seq_model.retrieve(conn, seq_id))
        if updated is None:
            # 并发下被其他请求抢先入账：不覆盖，按既有记录回读。
            return _detail(conn, seq_model.retrieve(conn, seq_id))        # 乱序补回的定角记录按原领角入账后，重排相邻锚点段。
        sequence_row = seq_model.retrieve(conn, seq_id, lock=True)
        _replan_locked(conn, sequence_row)
        audit.record(conn, actor_id, "sequence.act_fixed", seq_id, {
            "act": act_sequence, "angle_deg": data.angle_deg,
            "curve_run_id": str(data.curve_run_id),
        })
        return _detail(conn, seq_model.retrieve(conn, seq_id))


def switch_curve(seq_id, data: SwitchCurveInput, actor_id):
    with pool.connection() as conn:
        sequence_row = seq_model.retrieve(conn, seq_id, lock=True)
        if sequence_row is None:
            raise Problem(404, "sequence_missing", "Sequence was not found.")
        run = _approved_run(conn, data.curve_run_id)
        seq_model.attach_curve(conn, seq_id, run["id"], run["report"])
        if sequence_row["active_curve_run_id"] != run["id"]:
            seq_model.set_active_curve(conn, seq_id, run["id"])
            sequence_row = seq_model.retrieve(conn, seq_id, lock=True)
        # 换曲线后：未定幕用新曲线，已定角照用；整体重排以刷新相邻段。
        _replan_locked(conn, sequence_row)
        audit.record(conn, actor_id, "sequence.curve_switched", seq_id, {
            "curve_run_id": str(data.curve_run_id),
        })
        return _detail(conn, seq_model.retrieve(conn, seq_id))


def replan(seq_id, actor_id):
    """手动重排（重试入口）：只依据现有定角账与曲线快照重新计算，不改动任何定角。"""
    with pool.connection() as conn:
        sequence_row = seq_model.retrieve(conn, seq_id, lock=True)
        if sequence_row is None:
            raise Problem(404, "sequence_missing", "Sequence was not found.")
        _replan_locked(conn, sequence_row)
        audit.record(conn, actor_id, "sequence.replanned", seq_id, {})
        return _detail(conn, seq_model.retrieve(conn, seq_id))
