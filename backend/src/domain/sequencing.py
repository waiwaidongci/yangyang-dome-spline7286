"""连排求角：在标定角域内按获批样条为每一幕反解目标亮度对应的角度。

纯领域逻辑，不接触数据库或网络。规划结果是一份幕级清单，由服务层持久化。

规则（对应交接说明）：

* 每幕目标亮度只能在曲线标定角域内反解；越界或样条达不到该亮度则该幕不可解。
* 未定幕使用当前获批曲线；已定角的幕保留定角时刻的曲线与角度，换曲线不重算。
* 从起始实测角（或上一处已定角）接到下一处定角，末段一直排到收场（最后一幕）。
* 每一步（每幕）转角差不得超过该幕的上限；某段转不过去只停该段，后续段落继续。
* 同一段落一旦在某幕停住，其后到下一个锚点之间的幕都不再分配角度。
"""
import math

import numpy as np
from scipy.interpolate import BSpline

from src.domain.numeric import number


# 反解时的网格密度与二分精度。
GRID_STEPS = 2001
BISECTION_STEPS = 48


class Curve:
    """获批样条的不可变快照，来源是审核通过的运行报告。"""

    def __init__(self, curve_id, knots, coefficients, degree=3):
        self.id = str(curve_id)
        self.knots = np.asarray(knots, dtype=float)
        self.coefficients = np.asarray(coefficients, dtype=float)
        self.degree = int(degree)
        self.spline = BSpline(self.knots, self.coefficients, self.degree, extrapolate=False)
        # 固定边界的三次 B 样条在两端节点处取系数，且曲线只在 [首,末] 节点上有定义。
        self.domain = (float(self.knots[self.degree]), float(self.knots[-self.degree - 1]))

    @classmethod
    def from_run_report(cls, curve_id, report):
        diagnostics = report["diagnostics"]
        return cls(curve_id, diagnostics["knots"], diagnostics["spline_coefficients"],
                   diagnostics.get("degree", 3))

    def luminance(self, angle):
        value = float(self.spline(angle))
        return value if math.isfinite(value) else np.nan

    def invert(self, target, reference):
        """在标定角域内反解亮度 target 对应的角度。

        样条可能非单调，因此枚举所有跨零区间并分别二分，再选取距 reference 最近、
        且落在标定角域内的解。无解返回 None。
        """
        left, right = self.domain
        if not (left <= reference <= right):
            reference = (left + right) / 2.0
        grid = np.linspace(left, right, GRID_STEPS)
        values = np.asarray([self.spline(x) for x in grid])
        residual = values - target
        candidates = []
        for i in range(len(grid) - 1):
            r0, r1 = residual[i], residual[i + 1]
            if not (np.isfinite(r0) and np.isfinite(r1)):
                continue
            if r0 == 0.0:
                candidates.append(float(grid[i]))
                continue
            if r0 * r1 < 0.0:
                lo, hi = float(grid[i]), float(grid[i + 1])
                flo = float(r0)
                for _ in range(BISECTION_STEPS):
                    mid = (lo + hi) / 2.0
                    fm = float(self.spline(mid)) - target
                    if not math.isfinite(fm):
                        break
                    if flo * fm <= 0.0:
                        hi = mid
                    else:
                        lo, flo = mid, fm
                candidates.append((lo + hi) / 2.0)
        # 网格末端恰好命中。
        if np.isfinite(residual[-1]) and residual[-1] == 0.0:
            candidates.append(float(grid[-1]))
        if not candidates:
            return None
        angle = min(candidates, key=lambda x: abs(x - reference))
        if not (left <= angle <= right):
            return None
        return number(angle)


def _candidate_angle(curve, target, reference):
    """单幕反解，返回 (角度, 状态说明)。"""
    target = float(target)
    angle = curve.invert(target, reference)
    if angle is not None:
        return angle, "planned"
    # 反解失败时区分两种情形：目标超出曲线在标定角域上的可达亮度范围，
    # 还是落在范围内但数值上找不到稳定交点。非单调样条的内部极值也纳入判断。
    left, right = curve.domain
    grid = np.linspace(left, right, GRID_STEPS)
    values = np.asarray([curve.spline(x) for x in grid], dtype=float)
    values = values[np.isfinite(values)]
    if values.size and (target < float(values.min()) - 1e-9 or target > float(values.max()) + 1e-9):
        return None, "target_out_of_range"
    return None, "unresolved"


def plan_sequence(acts, curves, active_curve_id, start_angle):
    """对整台节目做一次连排规划。

    参数
    ----
    acts: 按幕序排列的列表，每项为字典，键为
        sequence      幕序（从 0 起）
        target        目标亮度
        step_limit    该幕转角差上限（度，正数）
        fixed_angle   已定角则为浮点数，否则 None
        fixed_curve_id 定角时刻的曲线 ID（已定角时必填）
    curves: {curve_id: Curve}，包含 active 曲线及所有定角引用到的历史曲线。
    active_curve_id: 当前获批曲线 ID，未定幕一律使用它。
    start_angle: 起始实测角。

    返回幕级结果列表，每幕包含：
        angle              规划/定角角度；不可解或段落停住时为 None
        curve_id           角度所依据的曲线
        status             fixed | planned | unresolved | target_out_of_range | blocked
        reason             非 planned/fixed 时的说明
        segment_id         所属锚点段（两个定角锚点之间为一段）
        turn_delta         相对前一有效角度的转角差；首段首幕相对起始实测角
        within_limit       转角差是否满足该幕上限
    """
    if not acts:
        return []
    active = curves[active_curve_id]
    start_angle = float(start_angle)
    if not math.isfinite(start_angle):
        raise ValueError("start_angle must be finite.")

    ordered = sorted(acts, key=lambda item: item["sequence"])
    if [item["sequence"] for item in ordered] != list(range(len(ordered))):
        raise ValueError("Act sequence must be contiguous and start at zero.")

    # 先为每个未定幕反解目标角度（仅用当前获批曲线），定角幕原样保留。
    resolved = []
    reference = start_angle
    for item in ordered:
        if item["fixed_angle"] is not None:
            curve_id = item["fixed_curve_id"]
            if curve_id not in curves:
                raise ValueError(f"Missing curve {curve_id} retained by fixed act {item['sequence']}.")
            resolved.append({
                "sequence": item["sequence"],
                "target": item["target"],
                "step_limit": float(item["step_limit"]),
                "angle": float(item["fixed_angle"]),
                "curve_id": curve_id,
                "status": "fixed",
                "reason": None,
            })
            reference = float(item["fixed_angle"])
            continue
        angle, status = _candidate_angle(active, item["target"], reference)
        resolved.append({
            "sequence": item["sequence"],
            "target": item["target"],
            "step_limit": float(item["step_limit"]),
            "angle": angle,
            "curve_id": active.id if angle is not None else None,
            "status": status,
            "reason": None if angle is not None else status,
        })
        if angle is not None:
            reference = angle

    # 锚点 = 起始实测角（虚拟）+ 所有定角幕。段落是相邻锚点之间的幕。
    anchors = [{"sequence": -1, "angle": start_angle}]
    anchors.extend({"sequence": item["sequence"], "angle": item["angle"]}
                   for item in resolved if item["status"] == "fixed")

    results = []
    for segment_id, (begin, end) in enumerate(zip(anchors, anchors[1:])):
        members = [item for item in resolved
                   if begin["sequence"] < item["sequence"] < end["sequence"]]
        blocked = False
        previous = begin["angle"]
        for item in members:
            entry = {**item, "segment_id": segment_id, "turn_delta": None, "within_limit": None}
            if blocked:
                entry.update(angle=None, curve_id=None, status="blocked",
                             reason="segment_stopped_upstream")
                results.append(entry)
                continue
            if item["angle"] is None:
                # 反解本身失败：只停这一段，后面同段的幕一并停住。
                blocked = True
                entry.update(turn_delta=None, within_limit=False)
                results.append(entry)
                continue
            delta = abs(item["angle"] - previous)
            entry["turn_delta"] = number(delta)
            entry["within_limit"] = delta <= item["step_limit"] + 1e-9
            if not entry["within_limit"]:
                blocked = True
                entry.update(angle=None, curve_id=None, status="blocked",
                             reason="turn_delta_exceeds_limit")
            else:
                previous = item["angle"]
            results.append(entry)
        # 锚点定角幕本身也要校验能否从上一个有效角度接得上；接不上只停该段，
        # 但定角角度是控制台事实，不能丢弃。
        anchor_item = next(item for item in resolved if item["sequence"] == end["sequence"])
        delta = abs(anchor_item["angle"] - previous)
        anchor_entry = {
            **anchor_item,
            "segment_id": segment_id,
            "turn_delta": number(delta),
            "within_limit": delta <= anchor_item["step_limit"] + 1e-9,
        }
        if not anchor_entry["within_limit"]:
            anchor_entry["reason"] = "fixed_turn_delta_exceeds_limit"
        results.append(anchor_entry)

    # 末段：最后一个锚点之后一直排到收场（最后一幕）。
    last_anchor = anchors[-1]
    tail_segment = len(anchors) - 1
    members = [item for item in resolved if item["sequence"] > last_anchor["sequence"]]
    blocked = False
    previous = last_anchor["angle"]
    for item in members:
        entry = {**item, "segment_id": tail_segment, "turn_delta": None, "within_limit": None}
        if blocked:
            entry.update(angle=None, curve_id=None, status="blocked",
                         reason="segment_stopped_upstream")
            results.append(entry)
            continue
        if item["angle"] is None:
            blocked = True
            entry.update(within_limit=False)
            results.append(entry)
            continue
        delta = abs(item["angle"] - previous)
        entry["turn_delta"] = number(delta)
        entry["within_limit"] = delta <= item["step_limit"] + 1e-9
        if not entry["within_limit"]:
            blocked = True
            entry.update(angle=None, curve_id=None, status="blocked",
                         reason="turn_delta_exceeds_limit")
        else:
            previous = item["angle"]
        results.append(entry)

    results.sort(key=lambda item: item["sequence"])
    return results


def summarize(results):
    """把规划结果压成服务层持久化用的摘要。"""
    planned = [r for r in results if r["status"] in ("planned", "fixed")]
    blocked = [r for r in results if r["status"] == "blocked"]
    unresolved = [r for r in results if r["status"] in ("unresolved", "target_out_of_range")]
    return {
        "act_count": len(results),
        "angle_count": len(planned),
        "blocked_count": len(blocked),
        "unresolved_count": len(unresolved),
        "complete": not blocked and not unresolved and bool(results),
    }
