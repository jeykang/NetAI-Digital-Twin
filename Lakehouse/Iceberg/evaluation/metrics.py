#!/usr/bin/env python3
"""Map-free PDMS (MF-PDMS) — the sub-metrics computable without an HD map.

**This is NOT EPDMS and must not be reported as it.** NAVSIM's EPDMS has nine
sub-metrics; four need map layers we do not have (see FEASIBILITY.md §3):
    DAC  drivable-area compliance   multiplier   needs drivable area
    DDC  driving-direction          multiplier   needs lane direction
    TLC  traffic-light compliance   multiplier   needs light states
    LK   lane keeping               weighted     needs lane graph
Because DAC/DDC/TLC are *multipliers*, dropping them does not degrade EPDMS — it
makes it undefined. MF-PDMS keeps EPDMS's structure and the five map-free terms:

    MF-PDMS = NC * (5*TTC + 5*EP + 2*HC + 2*EC) / 14

with weights inherited from EPDMS (LK's weight of 2 is removed from the
denominator). A score is comparable to other MF-PDMS scores, never to a published
EPDMS number.

Everything here consumes world-frame poses and boxes only, so it is dataset-
agnostic by construction.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional, Sequence

from scenario import AgentBox, Times

# nuPlan/NAVSIM-derived comfort bounds. dt is 0.5 s here, so jerk is a coarse
# finite difference — treat EC as an indicator, not a ride-quality measurement.
MAX_LON_ACCEL = 2.40
MAX_LON_DECEL = 4.05
MAX_LAT_ACCEL = 4.89
MAX_JERK = 8.37
MAX_YAW_RATE = 0.95

TTC_HORIZON_S = 1.0     # constant-velocity projection used for the TTC check
TTC_DT = 0.2
COLLISION_BUFFER = 0.0  # metres added to both footprints; 0 = geometric contact
# Spacing at which the path between two waypoints is tested for contact, the 10 Hz of
# NAVSIM's scorer. At 15 m/s the ego covers 7.5 m between waypoints 0.5 s apart, enough to
# pass through a pedestrian or a crossing car without touching it at either end.
CONTACT_DT_S = 0.1
# An actor that reaches past the rear bumper of the ego is beside it, not behind it. A little
# past it still is behind: in a bend, a bicycle that follows the ego a little to one side is
# past the line of the bumper when it hits the corner. Within this angle of straight behind
# (the one of NAVSIM) it may be further past it: there a bus that follows hits the ego's side.
BEHIND_ANGLE = math.radians(30)
PAST_BUMPER_M = 3.0             # within the angle, for the middle of its front
PAST_BUMPER_ASIDE_M = 0.3       # outside it, for every part of it
# A car that has gone back by more than this within a second is backing up. A plan to stand
# still wavers by less.
BACKING_M = 0.25
# At this speed or below, the ego stands (the threshold of nuPlan and NAVSIM).
STANDING_MPS = 0.05

# A heading taken from two positions is only as good as the distance between them.
# Below this baseline it is pose noise, and for a vehicle that has stopped it is
# atan2(0, 0) = "due east" whatever the road's direction. See segment_headings().
MIN_HEADING_BASELINE_M = 0.05
# The tightest turn a passenger car can drive, measured at the rear axle (a wheelbase of
# 2.85 m and front wheels at 35 degrees). See vehicle_headings().
MIN_TURN_RADIUS_M = 4.0


@dataclass
class Pose:
    t_us: int
    x: float
    y: float
    yaw: float


# ── geometry ────────────────────────────────────────────────────────────────
def _corners(x, y, yaw, length, width):
    c, s = math.cos(yaw), math.sin(yaw)
    hl, hw = length / 2.0, width / 2.0
    return [(x + c * dx - s * dy, y + s * dx + c * dy)
            for dx, dy in ((hl, hw), (hl, -hw), (-hl, -hw), (-hl, hw))]


def obb_overlap(a, b) -> bool:
    """Separating-axis test on two convex quads. Exact for oriented boxes."""
    for poly in (a, b):
        n = len(poly)
        for i in range(n):
            x1, y1 = poly[i]
            x2, y2 = poly[(i + 1) % n]
            ax, ay = -(y2 - y1), (x2 - x1)
            pa = [ax * px + ay * py for px, py in a]
            pb = [ax * px + ay * py for px, py in b]
            if max(pa) < min(pb) or max(pb) < min(pa):
                return False
    return True


def _boxes_hit(ex, ey, eyaw, el, ew, agent: AgentBox, center: float = 0.0) -> bool:
    """Do the two boxes touch? (ex, ey) is the ego's pose, and the middle of its box lies
    `center` metres ahead of that (Scenario.ego_center)."""
    ex, ey = ex + center * math.cos(eyaw), ey + center * math.sin(eyaw)
    # Broad phase: bounding-circle rejection before the exact SAT. Most agents in a
    # scene are tens of metres away, so this removes almost all of the OBB work.
    r = 0.5 * (math.hypot(el, ew) + math.hypot(agent.length, agent.width)) + COLLISION_BUFFER
    if (ex - agent.x) ** 2 + (ey - agent.y) ** 2 > r * r:
        return False
    return obb_overlap(
        _corners(ex, ey, eyaw, el + COLLISION_BUFFER, ew + COLLISION_BUFFER),
        _corners(agent.x, agent.y, agent.yaw, agent.length, agent.width))


def agent_at(track: Sequence[AgentBox], t_us: int, win_us: int = 200_000) -> Optional[AgentBox]:
    """Nearest box within win_us. Binary search — tracks are sorted, and this is
    called once per (pose, track, ttc-substep), so a linear min() dominated runtime."""
    if not track:
        return None
    i = bisect.bisect_left(Times(track), t_us)
    best = None
    for j in (i - 1, i, i + 1):
        if 0 <= j < len(track):
            d = abs(track[j].t_us - t_us)
            if best is None or d < best[0]:
                best = (d, track[j])
    return best[1] if best and best[0] <= win_us else None


def _agent_velocity(track: Sequence[AgentBox], t_us: int) -> tuple:
    """Finite-difference world velocity of a track around t_us."""
    if len(track) < 2:
        return (0.0, 0.0)
    i = min(range(len(track)), key=lambda k: abs(track[k].t_us - t_us))
    j = i + 1 if i + 1 < len(track) else i - 1
    dt = (track[j].t_us - track[i].t_us) / 1e6
    if abs(dt) < 1e-6:
        return (0.0, 0.0)
    return ((track[j].x - track[i].x) / dt, (track[j].y - track[i].y) / dt)


# ── sub-metrics ─────────────────────────────────────────────────────────────
def _behind(p: Pose, actor: AgentBox, rear: float) -> bool:
    """Is the actor behind the ego, so that it is the one to keep the distance?

    Its centre has to be behind the rear bumper, which is `rear` metres ahead of the pose. With
    the centre within BEHIND_ANGLE of straight behind the pose, the middle of its front (the end
    that is further ahead) may be past the bumper by less than PAST_BUMPER_M. Otherwise no part
    of it may be by PAST_BUMPER_ASIDE_M or more: a vehicle that crosses has half its width there.
    """
    c, s = math.cos(p.yaw), math.sin(p.yaw)
    along = c * (actor.x - p.x) + s * (actor.y - p.y)
    across = c * (actor.y - p.y) - s * (actor.x - p.x)
    if along >= rear:
        return False
    front = along + abs(math.cos(actor.yaw - p.yaw)) * actor.length / 2.0
    if abs(across) < -along * math.tan(BEHIND_ANGLE):
        return front < rear + PAST_BUMPER_M
    corner = front + abs(math.sin(actor.yaw - p.yaw)) * actor.width / 2.0
    return corner < rear + PAST_BUMPER_ASIDE_M


def _backs_up(way: List[Pose], p: Pose) -> bool:
    """Does the ego go back on its `way`, in the last second before the pose `p` or in the next?

    The next one counts because an actor close to the bumper is hit before the ego has gone far.
    """
    near = [q for q in way if abs(q.t_us - p.t_us) <= 1_000_000]
    c, s = math.cos(p.yaw), math.sin(p.yaw)
    return any(c * (b.x - a.x) + s * (b.y - a.y) < -BACKING_M
               for a, b in ((near[0], p), (p, near[-1])))


def _stands(before: Optional[Pose], p: Pose) -> bool:
    """Has the ego hardly moved from the pose `before` to the pose `p`?"""
    return before is not None and (
        math.hypot(p.x - before.x, p.y - before.y) <= STANDING_MPS * (p.t_us - before.t_us) / 1e6)


def _path(poses: List[Pose], start: Optional[Pose]) -> List[Pose]:
    """The way from `start` (left out) along the waypoints, a pose every CONTACT_DT_S."""
    out: List[Pose] = []
    before = start
    for p in poses:
        n = 1 if before is None else max(1, round((p.t_us - before.t_us) / (CONTACT_DT_S * 1e6)))
        for i in range(1, n):
            f = i / n
            out.append(Pose(before.t_us + round(f * (p.t_us - before.t_us)),
                            before.x + f * (p.x - before.x), before.y + f * (p.y - before.y),
                            before.yaw + f * math.remainder(p.yaw - before.yaw, 2 * math.pi)))
        out.append(p)
        before = p
    return out


def _contacts(poses: List[Pose], actors: Dict[str, List[AgentBox]], el: float, ew: float,
              start: Optional[Pose], center: float) -> tuple:
    """First contact of each track with the ego on its way along the plan.

    Returns (excused, at_fault): {track: from when on it does not count} for the tracks whose
    contact is not the ego's doing, and [(t_us, box), ...] for the others. Excused is a track that
      * touches the ego already at `start`, before the plan can change anything, or
      * runs into the ego while it stands (_stands), or
      * comes from behind (_behind, at the contact or just before it), unless the ego is
        backing up.
    A contact with a vehicle beside the moving ego counts, whichever of the two has changed
    lanes: only a map could tell. A replayed vehicle cannot react. One that has run into the
    ego drives on through it, so only the first contact says who hit whom, and whatever the
    track does after it does not count.
    """
    rear = center - el / 2.0
    path = _path(poses, start)
    way = path if start is None else [start, *path]
    excused, at_fault = {}, []
    for track_id, track in actors.items():
        before = start
        if start is not None:
            a = agent_at(track, start.t_us)
            if a is not None and _boxes_hit(start.x, start.y, start.yaw, el, ew, a, center):
                excused[track_id] = start.t_us
                continue
        for p in path:
            a = agent_at(track, p.t_us)
            if a is not None and _boxes_hit(p.x, p.y, p.yaw, el, ew, a, center):
                came = None if before is None else agent_at(track, before.t_us)
                if _stands(before, p) or not _backs_up(way, p) and (
                        _behind(p, a, rear) or (came is not None and _behind(before, came, rear))):
                    excused[track_id] = p.t_us
                else:
                    at_fault.append((p.t_us, a))
                break
            before = p
    return excused, at_fault


def no_collision(poses: List[Pose], agents: Dict[str, List[AgentBox]],
                 el: float, ew: float, start: Optional[Pose] = None,
                 center: float = 0.0) -> tuple:
    """NC multiplier in {0,1}, plus a diagnostic dict.

    At-fault approximation: a contact is NOT counted against the ego when the actor
    struck it from behind or while it stood, or was touching it before the plan began
    (see _contacts). Without a map or right-of-way we cannot do NAVSIM's full at-fault
    logic, so this is deliberately the conservative, well-defined part of it. NAVSIM also
    excuses contacts at the side as long as the ego is in its lane; here they count.
    """
    return _verdict(_contacts(poses, agents, el, ew, start, center)[1])


def _verdict(at_fault: list) -> tuple:
    if not at_fault:
        return 1.0, {}
    t_us, box = min(at_fault, key=lambda contact: contact[0])
    return 0.0, {"collision_t_us": t_us, "collision_track": box.track_id,
                 "collision_vru": box.is_vru}


def time_to_collision(poses: List[Pose], agents: Dict[str, List[AgentBox]],
                      el: float, ew: float, start: Optional[Pose] = None,
                      center: float = 0.0, excused: Mapping[str, int] = MappingProxyType({})) -> float:
    """TTC in {0,1}: 0 if a constant-velocity projection from any planned pose
    collides within TTC_HORIZON_S. Ego is projected along its own planned path.

    As in no_collision, and as in NAVSIM, an actor behind the ego is the one that has
    to keep the distance: it does not count unless the ego is backing up. Nobody counts
    while the ego stands, and none of the `excused` tracks from its time on: before that
    it does, as the ego may have stopped at the last moment.
    """
    n = len(poses)
    rear = center - el / 2.0
    way = poses if start is None else [start, *poses]
    for i, p in enumerate(poses):
        if i + 1 < n:
            before, after = p, poses[i + 1]
        else:
            before, after = (poses[i - 1] if i else start), p
        evx = evy = 0.0
        if before is not None and after.t_us > before.t_us:
            dt = (after.t_us - before.t_us) / 1e6
            evx, evy = (after.x - before.x) / dt, (after.y - before.y) / dt
        steps = int(TTC_HORIZON_S / TTC_DT)
        backs_up = _backs_up(way, p)
        if _stands(before, after):
            continue
        for track_id, track in agents.items():
            if p.t_us >= excused.get(track_id, math.inf):
                continue
            a = agent_at(track, p.t_us)
            if a is None or (not backs_up and _behind(p, a, rear)):
                continue
            avx, avy = _agent_velocity(track, p.t_us)
            for k in range(1, steps + 1):
                tau = k * TTC_DT
                ex, ey = p.x + evx * tau, p.y + evy * tau
                ghost = AgentBox(a.t_us, a.track_id, a.x + avx * tau, a.y + avy * tau,
                                 a.yaw, a.length, a.width, a.label)
                if _boxes_hit(ex, ey, p.yaw, el, ew, ghost, center):
                    return 0.0
    return 1.0


def ego_progress(poses: List[Pose], human: List[Pose], min_progress_m: float = 1.0) -> float:
    """EP in [0,1]: planned path length over the human's, on the same horizon.

    Map-free substitute for NAVSIM's route-projected progress. If the human barely
    moved (stopped at a light), progress is not informative and EP is 1.0 —
    otherwise every policy would be rewarded for creeping forward at a red light.
    """
    def plen(ps):
        return sum(math.hypot(ps[i + 1].x - ps[i].x, ps[i + 1].y - ps[i].y)
                   for i in range(len(ps) - 1))
    h = plen(human)
    if h < min_progress_m:
        return 1.0
    return max(0.0, min(1.0, plen(poses) / h))


def _polyfit(ts: List[float], ys: List[float], deg: int) -> List[float]:
    """Least-squares polynomial fit via normal equations. Stdlib only.

    Returns coefficients c with y ~ sum(c[k] * t**k). Gaussian elimination on a
    (deg+1) system is ample here: deg <= 3 and the design matrix is tiny.
    """
    n = deg + 1
    A = [[sum(t ** (i + j) for t in ts) for j in range(n)] + [sum(y * t ** i for t, y in zip(ts, ys))]
         for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(A[r][col]))
        if abs(A[piv][col]) < 1e-12:
            return [0.0] * n
        A[col], A[piv] = A[piv], A[col]
        pv = A[col][col]
        A[col] = [v / pv for v in A[col]]
        for r in range(n):
            if r != col and A[r][col]:
                f = A[r][col]
                A[r] = [a - f * b for a, b in zip(A[r], A[col])]
    return [A[i][n] for i in range(n)]


def segment_headings(points: Sequence[Sequence[float]],
                     start_heading: Optional[float] = None) -> List[float]:
    """Direction of travel on each segment points[i] -> points[i+1] of an (x, y) path.

    A heading is measured once the path has moved MIN_HEADING_BASELINE_M away from
    the point where the last one was measured; until then the previous heading
    stands, so a vehicle that stops keeps facing the way it was driving and one
    that creeps gets its heading over a baseline long enough to mean something.
    Segments before the first measurable movement take `start_heading`, or the
    first heading measured afterwards when none is given (0.0 for a path that
    never moves: every derivative of a constant is zero, whichever constant).

    At normal speed every segment is longer than the baseline, and this is plain
    atan2 of each segment's displacement.
    """
    out: List[Optional[float]] = []
    anchor, heading = points[0], start_heading
    for nxt in points[1:]:
        dx, dy = nxt[0] - anchor[0], nxt[1] - anchor[1]
        if math.hypot(dx, dy) >= MIN_HEADING_BASELINE_M:
            heading, anchor = math.atan2(dy, dx), nxt
        out.append(heading)
    first = next((h for h in out if h is not None), 0.0)
    return [first if h is None else h for h in out]


def vehicle_headings(points: Sequence[Sequence[float]], start_heading: float) -> List[float]:
    """Where a car that starts at points[0] and drives through the others faces at each of them.

    Over the stretch from the point before to the point after, the car faces on average the
    way it moves (or the opposite one when it backs up). It turns evenly along that stretch,
    but never on the spot: over a distance d by d / MIN_TURN_RADIUS_M at most. Without that
    limit, a plan that wavers by a few centimetres around a standing car would swing the
    front of the car into the next lane.
    """
    out, heading = [], start_heading
    for before, here, after in zip(points, points[1:], [*points[2:], points[-1]]):
        step, rest = math.dist(before, here), math.dist(here, after)
        if step > 0.0:
            travel = math.atan2(after[1] - before[1], after[0] - before[0])
            turn = math.remainder(travel - heading, 2 * math.pi)
            if abs(turn) > math.pi / 2:             # backing up
                turn -= math.copysign(math.pi, turn)
            turn *= 2 * step / (step + rest)        # `turn` is reached half-way to `after`
            limit = step / MIN_TURN_RADIUS_M
            heading += max(-limit, min(limit, turn))
        out.append(heading)
    return out


def _kinematics(poses: List[Pose]) -> dict:
    """Peak speeding up, slowing down, |lat accel|, |jerk| and |yaw rate| over a pose list.

    Derivatives come from a least-squares CUBIC fit to the speed and heading
    profiles rather than from raw finite differences. That matters: differentiating
    sampled position three times amplifies pose noise by 1/dt^3, and the naive
    version scored the *recorded human trajectory* at EC=0.62 — i.e. it was
    measuring differentiation noise, not ride quality. The oracle policy exists to
    catch exactly this class of bug.
    """
    if len(poses) < 4:
        return {"lon_accel": 0.0, "lon_decel": 0.0, "lat_accel": 0.0, "jerk": 0.0,
                "yaw_rate": 0.0}
    t0 = poses[0].t_us
    ts, sp, yaw = [], [], []
    # Not atan2 per segment: a stopped vehicle would "turn" to heading 0 and score
    # a yaw rate that depends on which way the road happens to point.
    headings = segment_headings([(p.x, p.y) for p in poses])
    for i in range(len(poses) - 1):
        dt = max(1e-3, (poses[i + 1].t_us - poses[i].t_us) / 1e6)
        ts.append((poses[i].t_us - t0) / 1e6 + dt / 2.0)
        sp.append(math.hypot(poses[i + 1].x - poses[i].x, poses[i + 1].y - poses[i].y) / dt)
        h = headings[i]
        if yaw:                                        # unwrap
            h = yaw[-1] + ((h - yaw[-1] + math.pi) % (2 * math.pi) - math.pi)
        yaw.append(h)

    deg = 3 if len(ts) >= 5 else 2
    cs = _polyfit(ts, sp, deg)
    cy = _polyfit(ts, yaw, min(deg, 2))

    def dv(c, t, order):
        out = 0.0
        for k in range(order, len(c)):
            f = 1.0
            for m in range(order):
                f *= (k - m)
            out += c[k] * f * t ** (k - order)
        return out

    accs = [dv(cs, t, 1) for t in ts]
    jrks = [dv(cs, t, 2) for t in ts]
    yrs = [dv(cy, t, 1) for t in ts]
    lat = [abs(s * y) for s, y in zip(sp, yrs)]
    return {"lon_accel": max(0.0, max(accs)), "lon_decel": max(0.0, -min(accs)),
            "lat_accel": max(lat),
            "jerk": max(abs(j) for j in jrks), "yaw_rate": max(abs(y) for y in yrs)}


def extended_comfort(poses: List[Pose]) -> float:
    """EC in [0,1]: fraction of absolute comfort bounds respected."""
    k = _kinematics(poses)
    checks = [k["lon_accel"] <= MAX_LON_ACCEL and k["lon_decel"] <= MAX_LON_DECEL,
              k["lat_accel"] <= MAX_LAT_ACCEL,
              k["jerk"] <= MAX_JERK,
              k["yaw_rate"] <= MAX_YAW_RATE]
    return sum(checks) / len(checks)


def history_comfort(poses: List[Pose], history: List[Pose]) -> float:
    """HC in [0,1]: comfort relative to how this clip was actually driven.

    A trajectory that is aggressive by absolute standards but no more aggressive
    than the recorded human on the same road should not be punished — that is what
    NAVSIM's history-relative comfort is for. Bound = max(absolute, 1.5x history).
    """
    if len(history) < 3:
        return extended_comfort(poses)
    h = _kinematics(history)
    k = _kinematics(poses)
    checks = [k["lon_accel"] <= max(MAX_LON_ACCEL, 1.5 * h["lon_accel"])
              and k["lon_decel"] <= max(MAX_LON_DECEL, 1.5 * h["lon_decel"]),
              k["lat_accel"] <= max(MAX_LAT_ACCEL, 1.5 * h["lat_accel"]),
              k["jerk"] <= max(MAX_JERK, 1.5 * h["jerk"]),
              k["yaw_rate"] <= max(MAX_YAW_RATE, 1.5 * h["yaw_rate"])]
    return sum(checks) / len(checks)


WEIGHTS = {"ttc": 5.0, "ep": 5.0, "hc": 2.0, "ec": 2.0}


def mf_pdms(poses: List[Pose], human: List[Pose], history: List[Pose],
            agents: Dict[str, List[AgentBox]], el: float, ew: float,
            center: float = 0.0) -> dict:
    """All five sub-metrics plus the aggregate, as a flat dict.

    `el` and `ew` are the length and width of the ego's box, `center` how far its middle
    lies ahead of the pose (Scenario.ego_center)."""
    origin = history[-1:]  # planned waypoints and recorded future both start at this ego pose
    start = history[-1] if history else None
    excused, at_fault = _contacts(poses, agents, el, ew, start, center)
    nc, diag = _verdict(at_fault)
    sub = {
        "nc": nc,
        "ttc": time_to_collision(poses, agents, el, ew, start, center, excused),
        "ep": ego_progress(origin + poses, origin + human),
        "hc": history_comfort(poses, history),
        "ec": extended_comfort(poses),
    }
    weighted = sum(WEIGHTS[k] * sub[k] for k in WEIGHTS) / sum(WEIGHTS.values())
    sub["mf_pdms"] = sub["nc"] * weighted
    sub.update(diag)
    return sub
