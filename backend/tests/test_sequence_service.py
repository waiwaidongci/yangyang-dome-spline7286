"""连排服务层集成测试：真实 PostgreSQL 上的定角账、换曲线、重试与断网降级。"""
import pytest

from src.database import pool
from src.errors import Problem
from src.models import sequences as seq_model
from src.schemas.sequences import FixInput, SequenceInput, ActInput, SwitchCurveInput
from src.services import sequences as service
from tests.factories import insert_approved_run


def _input(run_id, acts, name=None, start=0.0):
    return SequenceInput(
        name=name or _next_name(),
        curve_run_id=run_id,
        start_angle=start,
        acts=[ActInput(**act) for act in acts],
    )


_SEQ_COUNTER = 0


def _next_name():
    global _SEQ_COUNTER
    _SEQ_COUNTER += 1
    return f"sequence-{_SEQ_COUNTER:04d}"


def _basic_acts():
    return [
        {"sequence": 0, "target_cd_m2": 40.0, "step_limit_deg": 30.0},
        {"sequence": 1, "target_cd_m2": 50.0, "step_limit_deg": 30.0},
        {"sequence": 2, "target_cd_m2": 60.0, "step_limit_deg": 30.0},
        {"sequence": 3, "target_cd_m2": 70.0, "step_limit_deg": 30.0},
    ]


def test_create_plans_every_act_on_active_curve(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    assert len(detail["plan"]) == 4
    assert all(row["status"] == "planned" for row in detail["plan"])
    assert detail["summary"]["complete"] is True
    # 每幕都回读得到角度与所用曲线。
    assert all(row["angle"] is not None and row["curve_run_id"] == str(run_id)
               for row in detail["plan"])
    with pool.connection() as conn:
        curves = seq_model.list_curves(conn, detail["id"])
    assert len(curves) == 1


def test_unapproved_run_rejected(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst, approved=False)
    with pytest.raises(Problem) as exc:
        service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    assert exc.value.code == "curve_not_approved"


def test_fix_act_books_angle_and_replans_adjacent_segments(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    fixed = service.fix_act(
        detail["id"], 2,
        FixInput(angle_deg=33.0, curve_run_id=run_id),
        request_key="claim-1", actor_id=analyst,
    )
    row2 = next(row for row in fixed["plan"] if row["sequence"] == 2)
    assert row2["status"] == "fixed"
    assert row2["angle"] == 33.0
    assert row2["curve_run_id"] == str(run_id)
    # 锚点把节目单分成两段。
    segments = {row["sequence"]: row["segment_id"] for row in fixed["plan"]}
    assert segments[0] == segments[1] == 0
    assert segments[2] == 0
    assert segments[3] == 1
    # 定角账已落库。
    with pool.connection() as conn:
        stored = seq_model.get_act(conn, detail["id"], 2, lock=False)
    assert stored["fixed_angle"] == 33.0
    assert stored["request_key"] == "claim-1"


def test_fix_retry_with_same_key_does_not_double_book(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    service.fix_act(detail["id"], 1, FixInput(angle_deg=20.0, curve_run_id=run_id),
                    "k-1", analyst)
    # 重试携带不同角度也必须被忽略，按原领角回读。
    again = service.fix_act(detail["id"], 1, FixInput(angle_deg=21.0, curve_run_id=run_id),
                            "k-1", analyst)
    row1 = next(row for row in again["plan"] if row["sequence"] == 1)
    assert row1["angle"] == 20.0
    with pool.connection() as conn:
        assert seq_model.get_act(conn, detail["id"], 1, lock=False)["fixed_angle"] == 20.0


def test_fix_with_different_key_after_booking_is_conflict(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    service.fix_act(detail["id"], 1, FixInput(angle_deg=20.0, curve_run_id=run_id),
                    "k-1", analyst)
    with pytest.raises(Problem) as exc:
        service.fix_act(detail["id"], 1, FixInput(angle_deg=21.0, curve_run_id=run_id),
                        "k-2", analyst)
    assert exc.value.code == "act_already_fixed"


def test_out_of_order_fix_replans_neighbor_segments(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    # 先定第 3 幕，再补第 1 幕（乱序补回）。
    service.fix_act(detail["id"], 3, FixInput(angle_deg=55.0, curve_run_id=run_id),
                    "late-3", analyst)
    final = service.fix_act(detail["id"], 1, FixInput(angle_deg=18.0, curve_run_id=run_id),
                            "late-1", analyst)
    by_seq = {row["sequence"]: row for row in final["plan"]}
    assert by_seq[1]["status"] == "fixed"
    assert by_seq[3]["status"] == "fixed"
    # 两个锚点之间的第 2 幕属于新段，仍按当前曲线规划。
    assert by_seq[2]["segment_id"] == 1
    assert by_seq[2]["status"] == "planned"
    assert by_seq[0]["segment_id"] == 0


def test_switch_curve_keeps_fixed_angles_and_replans_unfixed(db, actor):
    analyst = actor["analyst"][0]
    old_id, _ = insert_approved_run(analyst, knots=7, seed=1)
    new_id, _ = insert_approved_run(analyst, knots=9, seed=2)
    detail = service.create(_input(old_id, _basic_acts(), _next_name()), analyst)
    service.fix_act(detail["id"], 1, FixInput(angle_deg=22.0, curve_run_id=old_id),
                    "fix-1", analyst)
    switched = service.switch_curve(detail["id"], SwitchCurveInput(curve_run_id=new_id), analyst)
    by_seq = {row["sequence"]: row for row in switched["plan"]}
    # 已定角照用旧曲线。
    assert by_seq[1]["status"] == "fixed"
    assert by_seq[1]["angle"] == 22.0
    assert by_seq[1]["curve_run_id"] == str(old_id)
    # 未定幕改用新曲线。
    for seq in (0, 2, 3):
        assert by_seq[seq]["curve_run_id"] == str(new_id)
        assert by_seq[seq]["status"] == "planned"
    # 两条曲线快照都可回读。
    with pool.connection() as conn:
        curve_ids = {str(row["run_id"]) for row in seq_model.list_curves(conn, detail["id"])}
    assert {str(old_id), str(new_id)} <= curve_ids


def test_replan_is_safe_retry_and_deterministic(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    service.fix_act(detail["id"], 2, FixInput(angle_deg=33.0, curve_run_id=run_id),
                    "fix", analyst)
    once = service.replan(detail["id"], analyst)
    twice = service.replan(detail["id"], analyst)
    assert once["plan"] == twice["plan"]
    with pool.connection() as conn:
        stored = seq_model.get_act(conn, detail["id"], 2, lock=False)
    assert stored["fixed_angle"] == 33.0


def test_step_limit_violation_blocks_only_its_segment(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    acts = [
        {"sequence": 0, "target_cd_m2": 80.0, "step_limit_deg": 1.0},
        {"sequence": 1, "target_cd_m2": 81.0, "step_limit_deg": 30.0},
        {"sequence": 2, "target_cd_m2": 60.0, "step_limit_deg": 30.0},
        {"sequence": 3, "target_cd_m2": 61.0, "step_limit_deg": 30.0},
    ]
    detail = service.create(_input(run_id, acts, _next_name()), analyst)
    by_seq = {row["sequence"]: row for row in detail["plan"]}
    assert by_seq[0]["status"] == "blocked"
    assert by_seq[1]["status"] == "blocked"
    # 在第 2 幕定角，新段落恢复规划。
    fixed = service.fix_act(detail["id"], 2, FixInput(angle_deg=40.0, curve_run_id=run_id),
                            "anchor", analyst)
    by_seq = {row["sequence"]: row for row in fixed["plan"]}
    assert by_seq[2]["status"] == "fixed"
    assert by_seq[3]["status"] == "planned"
    assert fixed["summary"]["complete"] is False


def test_fix_works_without_redis(db, actor, monkeypatch):
    # 断网降级：Redis 抛错时定角（仅依赖 PostgreSQL）仍可入账。
    from src import cache

    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)

    class BrokenRedis:
        def __getattr__(self, _name):
            raise ConnectionError("redis offline")

    monkeypatch.setattr(cache, "client", BrokenRedis())
    fixed = service.fix_act(detail["id"], 0, FixInput(angle_deg=10.0, curve_run_id=run_id),
                            "offline-claim", analyst)
    row0 = next(row for row in fixed["plan"] if row["sequence"] == 0)
    assert row0["status"] == "fixed"
    assert row0["angle"] == 10.0


def test_offline_claim_replays_with_original_timestamp(db, actor):
    from datetime import datetime, timedelta, timezone

    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    detail = service.create(_input(run_id, _basic_acts(), _next_name()), analyst)
    # 控制台在过去时刻离线领角，恢复网络后补回；claimed_at 保留原时间。
    claimed = datetime.now(timezone.utc) - timedelta(minutes=15)
    fixed = service.fix_act(
        detail["id"], 2,
        FixInput(angle_deg=33.0, curve_run_id=run_id,
                 received_curve_run_id=run_id, claimed_at=claimed),
        request_key="offline-claim-2", actor_id=analyst,
    )
    with pool.connection() as conn:
        stored = seq_model.get_act(conn, detail["id"], 2, lock=False)
    assert stored["claimed_at"] == claimed
    assert stored["fixed_at"] == claimed
    row2 = next(row for row in fixed["plan"] if row["sequence"] == 2)
    assert row2["status"] == "fixed"
    # 相邻段已按补回的锚点重排。
    assert row2["segment_id"] == 0
    assert next(row for row in fixed["plan"] if row["sequence"] == 3)["segment_id"] == 1


def test_contiguous_sequence_validated(db, actor):
    analyst = actor["analyst"][0]
    run_id, _ = insert_approved_run(analyst)
    data = SequenceInput(
        name=_next_name(), curve_run_id=run_id, start_angle=0.0,
        acts=[ActInput(sequence=0, target_cd_m2=40.0, step_limit_deg=30.0),
              ActInput(sequence=2, target_cd_m2=50.0, step_limit_deg=30.0)],
    )
    with pytest.raises(Problem) as exc:
        service.create(data, analyst)
    assert exc.value.code == "sequence_not_contiguous"
