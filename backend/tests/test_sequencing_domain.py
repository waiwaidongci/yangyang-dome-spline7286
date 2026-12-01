"""连排求角纯领域逻辑测试：反解、分段、转角上限、换曲线保留定角。"""
import numpy as np
import pytest
from scipy.interpolate import BSpline

from src.domain.sequencing import Curve, plan_sequence, summarize


def make_curve(curve_id, coefficients, domain=(0.0, 88.0), degree=3):
    """构造固定边界样条：内部均匀 5 个节点，端节点重复 degree+1 次。"""
    left, right = domain
    knots = np.concatenate((
        np.repeat(left, degree + 1),
        np.linspace(left, right, 7)[1:-1],
        np.repeat(right, degree + 1),
    ))
    assert len(knots) == len(coefficients) + degree + 1
    return Curve(curve_id, knots, coefficients, degree)


def monotonic_curve(curve_id="c1", slope=0.8, intercept=30.0):
    # 让系数近似一条单调直线：deg3 + 9 个系数。
    coeffs = intercept + slope * np.linspace(0, 88, 9)
    return make_curve(curve_id, coeffs)


def test_invert_finds_angle_for_monotonic_curve():
    curve = monotonic_curve()
    angle = curve.invert(60.0, reference=0.0)
    assert angle is not None
    assert curve.domain[0] <= angle <= curve.domain[1]
    assert abs(curve.luminance(angle) - 60.0) == pytest.approx(0.0, abs=1e-5)


def test_invert_target_outside_domain_returns_none():
    curve = monotonic_curve()
    assert curve.invert(5000.0, reference=40.0) is None
    assert curve.invert(-5.0, reference=40.0) is None


def test_invert_picks_root_nearest_reference_for_non_monotonic_curve():
    # 对称拱形：亮率先升后降，同一亮度有两个交点。
    x = np.linspace(0, 88, 400)
    target_profile = 40.0 + 30.0 * np.sin(np.pi * x / 88.0)
    knots = np.concatenate((np.repeat(0.0, 4), np.linspace(0, 88, 9)[1:-1], np.repeat(88.0, 4)))
    basis = BSpline.design_matrix(x, knots, 3).toarray()
    coeffs, *_ = np.linalg.lstsq(basis, target_profile, rcond=None)
    curve = Curve("arch", knots, coeffs)
    target = 50.0
    near_left = curve.invert(target, reference=10.0)
    near_right = curve.invert(target, reference=80.0)
    assert near_left is not None and near_right is not None
    assert near_left < near_right
    assert abs(curve.luminance(near_left) - target) == pytest.approx(0.0, abs=1e-5)
    assert abs(curve.luminance(near_right) - target) == pytest.approx(0.0, abs=1e-5)


def test_plan_all_acts_on_single_tail_segment():
    curve = monotonic_curve()
    acts = [
        {"sequence": 0, "target": 40.0, "step_limit": 20.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 1, "target": 48.0, "step_limit": 20.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 2, "target": 55.0, "step_limit": 20.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    results = plan_sequence(acts, {curve.id: curve}, curve.id, start_angle=0.0)
    assert [r["sequence"] for r in results] == [0, 1, 2]
    assert all(r["status"] == "planned" for r in results)
    assert all(r["within_limit"] for r in results)
    assert all(r["segment_id"] == 0 for r in results)
    assert summarize(results)["complete"] is True
    # 角度应随亮度单调增加。
    angles = [r["angle"] for r in results]
    assert angles == sorted(angles)


def test_step_limit_violation_stops_only_that_segment():
    curve = monotonic_curve(slope=1.0)
    acts = [
        # 从起始角 0 到第一幕目标亮度 80 对应角度约 50 度，上限 10 -> 转不过去。
        {"sequence": 0, "target": 80.0, "step_limit": 10.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 1, "target": 82.0, "step_limit": 10.0, "fixed_angle": None, "fixed_curve_id": None},
        # 定角锚点：另起一段。
        {"sequence": 2, "target": 60.0, "step_limit": 10.0, "fixed_angle": 30.0, "fixed_curve_id": "c1"},
        {"sequence": 3, "target": 62.0, "step_limit": 10.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    results = plan_sequence(acts, {curve.id: curve}, curve.id, start_angle=0.0)
    assert results[0]["status"] == "blocked"
    assert results[0]["reason"] == "turn_delta_exceeds_limit"
    # 同段后续幕被上游停住连带阻塞。
    assert results[1]["status"] == "blocked"
    assert results[1]["reason"] == "segment_stopped_upstream"
    # 新段从定角锚点重新开始，定角幕本身保留角度。
    assert results[2]["status"] == "fixed"
    assert results[2]["angle"] == 30.0
    assert results[3]["status"] == "planned"
    assert results[3]["segment_id"] == 1
    summary = summarize(results)
    assert summary["blocked_count"] == 2
    assert summary["complete"] is False


def test_blocked_segment_resumes_at_next_fixed_anchor():
    curve = monotonic_curve()
    acts = [
        {"sequence": 0, "target": 90.0, "step_limit": 1.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 1, "target": 50.0, "step_limit": 30.0, "fixed_angle": 25.0, "fixed_curve_id": "c1"},
        {"sequence": 2, "target": 52.0, "step_limit": 30.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    results = plan_sequence(acts, {curve.id: curve}, curve.id, start_angle=0.0)
    assert results[0]["status"] == "blocked"
    assert results[1]["status"] == "fixed"
    assert results[2]["status"] == "planned"
    assert results[2]["segment_id"] == 1


def test_target_out_of_range_marks_unresolved_and_stops_segment():
    curve = monotonic_curve(intercept=30.0, slope=0.5)  # 亮度范围约 30..74
    acts = [
        {"sequence": 0, "target": 110.0, "step_limit": 88.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 1, "target": 40.0, "step_limit": 88.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 2, "target": 42.0, "step_limit": 88.0, "fixed_angle": 20.0, "fixed_curve_id": "c1"},
    ]
    results = plan_sequence(acts, {curve.id: curve}, curve.id, start_angle=0.0)
    assert results[0]["status"] == "target_out_of_range"
    assert results[1]["status"] == "blocked"
    # 定角锚点开启新段，不受影响。
    assert results[2]["status"] == "fixed"


def test_fixed_act_keeps_angle_when_active_curve_changes():
    old = monotonic_curve("old", slope=0.8, intercept=30.0)
    new = monotonic_curve("new", slope=1.2, intercept=20.0)
    acts = [
        {"sequence": 0, "target": 50.0, "step_limit": 88.0, "fixed_angle": 12.5, "fixed_curve_id": "old"},
        {"sequence": 1, "target": 50.0, "step_limit": 88.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    results = plan_sequence(acts, {"old": old, "new": new}, "new", start_angle=0.0)
    assert results[0]["status"] == "fixed"
    assert results[0]["angle"] == 12.5
    assert results[0]["curve_id"] == "old"
    # 未定幕必须使用新曲线。
    assert results[1]["status"] == "planned"
    assert results[1]["curve_id"] == "new"
    new_angle = results[1]["angle"]
    assert abs(new.luminance(new_angle) - 50.0) == pytest.approx(0.0, abs=1e-5)
    assert new_angle != 12.5


def test_fixed_anchor_beyond_step_limit_keeps_angle_but_flags():
    curve = monotonic_curve()
    acts = [
        {"sequence": 0, "target": 80.0, "step_limit": 5.0, "fixed_angle": 60.0, "fixed_curve_id": "c1"},
        {"sequence": 1, "target": 81.0, "step_limit": 30.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    results = plan_sequence(acts, {curve.id: curve}, curve.id, start_angle=0.0)
    # 定角是控制台事实：角度不丢，但超限被标记。
    assert results[0]["status"] == "fixed"
    assert results[0]["angle"] == 60.0
    assert results[0]["within_limit"] is False
    assert results[0]["reason"] == "fixed_turn_delta_exceeds_limit"
    # 后续幕从定角处继续（末段），按自身上限判断。
    assert results[1]["segment_id"] == 1
    assert results[1]["status"] == "planned"


def test_replan_is_deterministic_and_idempotent():
    curve = monotonic_curve()
    acts = [
        {"sequence": 0, "target": 40.0, "step_limit": 30.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 1, "target": 45.0, "step_limit": 30.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    first = plan_sequence(acts, {curve.id: curve}, curve.id, 5.0)
    second = plan_sequence(acts, {curve.id: curve}, curve.id, 5.0)
    assert first == second


def test_non_contiguous_sequence_rejected():
    curve = monotonic_curve()
    acts = [
        {"sequence": 0, "target": 40.0, "step_limit": 30.0, "fixed_angle": None, "fixed_curve_id": None},
        {"sequence": 2, "target": 45.0, "step_limit": 30.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    with pytest.raises(ValueError):
        plan_sequence(acts, {curve.id: curve}, curve.id, 0.0)


def test_empty_plan():
    assert plan_sequence([], {}, "c1", 0.0) == []
    assert summarize([]) == {
        "act_count": 0, "angle_count": 0, "blocked_count": 0,
        "unresolved_count": 0, "complete": False,
    }


def test_turn_delta_measured_from_start_angle_for_first_act():
    curve = monotonic_curve()
    acts = [
        {"sequence": 0, "target": 32.0, "step_limit": 5.0, "fixed_angle": None, "fixed_curve_id": None},
    ]
    results = plan_sequence(acts, {curve.id: curve}, curve.id, start_angle=2.0)
    first = results[0]
    expected = abs(first["angle"] - 2.0)
    assert first["turn_delta"] == pytest.approx(expected, abs=1e-6)
