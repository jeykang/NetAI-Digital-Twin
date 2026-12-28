#!/usr/bin/env python3
"""The policy contract, plus reference policies that calibrate the metric.

A consumer plugs in a driving model by implementing `Policy`:

    class MyPlanner:
        name = "my-planner"
        def plan(self, obs: Observation) -> list[tuple[float, float]]:
            # obs.ego_history / obs.agent_history contain data up to t0 ONLY
            return [(x, y), ...]   # obs.n_steps points, EGO FRAME at t0,
                                   # +x forward, +y left, at t0+(k+1)*dt

That is the whole interface: history in, ego-frame trajectory out. No dataset
knowledge, no map, no sensor handling. What else a policy needs, a route or a camera
for example, stands on its sheet (registry/policies/).

The reference policies exist to make a score readable. A metric with
no calibration is untrustworthy — you cannot tell 0.62 from a bug. Expected shape:
  ReplayHuman   ~1.0  (it IS the recorded future; anything less is an evaluator bug)
  Stationary    NC=1, EP~0   (safe and useless — the degenerate corner)
  ConstantVel   in between, collides in interactive scenes
  RouteIDM      drives without failures where others follow simple rules too
"""
from __future__ import annotations

import importlib
import math
from typing import Callable, List, Optional, Sequence, Tuple

from scenario import ROUTE_LENGTH_M, ROUTE_POINTS, Observation


class NoPlan(Exception):
    """What plan() raises when it can say itself why there is no plan: `reason` is an entry of
    evaluator.REASONS. None: the policy cannot be reached any more, and the run has to stop."""

    def __init__(self, text: str, reason: Optional[str] = None):
        super().__init__(text)
        self.reason = reason


class Policy:
    name = "policy"
    is_oracle = False
    needs_scenario = False      # oracles only; see ReplayHuman
    needs_sensors = False       # True restricts decision times to sensor coverage

    def plan(self, obs: Observation) -> List[Tuple[float, float]]:
        raise NotImplementedError


class Stationary(Policy):
    """Do nothing. Should score NC=1, EP~0 — the safe-and-useless corner."""
    name = "stationary"

    def plan(self, obs):
        return [(0.0, 0.0) for _ in range(obs.n_steps)]


class ConstantVelocity(Policy):
    """Hold the current speed and heading. The honest naive baseline."""
    name = "constant_velocity"

    def plan(self, obs):
        e = obs.ego_state
        speed = math.hypot(e.vx, e.vy)
        dt = obs.dt_s
        return [(speed * dt * (k + 1), 0.0) for k in range(obs.n_steps)]


class ConstantTurnRate(Policy):
    """Hold current speed and the yaw rate observed over the recent history."""
    name = "constant_turn_rate"

    def plan(self, obs):
        e = obs.ego_state
        speed = math.hypot(e.vx, e.vy)
        hist = obs.ego_history[-5:]
        yaw_rate = 0.0
        if len(hist) >= 2:
            dt_h = max(1e-3, (hist[-1].t_us - hist[0].t_us) / 1e6)
            d = (hist[-1].yaw - hist[0].yaw + math.pi) % (2 * math.pi) - math.pi
            yaw_rate = d / dt_h
        out, x, y, th = [], 0.0, 0.0, 0.0
        for _ in range(obs.n_steps):
            th += yaw_rate * obs.dt_s
            x += speed * obs.dt_s * math.cos(th)
            y += speed * obs.dt_s * math.sin(th)
            out.append((x, y))
        return out


class ReactiveIDM(Policy):
    """Rule-based car-follower: hold the observed yaw rate, brake for the lead agent.

    The reference ladder was missing its most informative rung. `constant_velocity`
    is naive because it ignores agents entirely, and the learned models sit only
    slightly above it — but that comparison cannot separate "the model perceives
    agents" from "the metric barely rewards it", because nothing in between existed.
    This is a competent non-learned planner: it sees the same agent tracks the
    metric scores against and reacts to them with IDM-style longitudinal control.

    Map-free by construction — it uses only the ego corridor and agent positions, so
    it runs on any dataset the adapter supports.
    """

    name = "reactive_idm"

    # IDM-ish constants (nuPlan-flavoured, deliberately unremarkable)
    DESIRED_GAP_S = 1.5      # time headway
    MIN_GAP_M = 5.0
    MAX_DECEL = 3.0          # m/s^2, comfortable
    CORRIDOR_HALF_W = 1.8    # m, lateral half-width of the "my lane" test
    MAX_BOX_AGE_US = 200_000  # an older box says where the actor was, not where it is

    def plan(self, obs):
        e = obs.ego_state
        speed = math.hypot(e.vx, e.vy)

        hist = obs.ego_history[-5:]
        yaw_rate = 0.0
        if len(hist) >= 2:
            dt_h = max(1e-3, (hist[-1].t_us - hist[0].t_us) / 1e6)
            d = (hist[-1].yaw - hist[0].yaw + math.pi) % (2 * math.pi) - math.pi
            yaw_rate = d / dt_h

        # nearest agent ahead, in the ego frame at t0
        c, s = math.cos(-e.yaw), math.sin(-e.yaw)
        gap = float("inf")
        for track in obs.agent_history.values():
            b = track[-1]
            if obs.t0_us - b.t_us > self.MAX_BOX_AGE_US:
                continue
            dx = c * (b.x - e.x) - s * (b.y - e.y)
            dy = s * (b.x - e.x) + c * (b.y - e.y)
            if dx > 0 and abs(dy) < self.CORRIDOR_HALF_W + b.width / 2:
                gap = min(gap, dx - b.length / 2 - obs.ego_center - obs.ego_length / 2)

        target = speed
        if gap < float("inf"):
            desired = self.MIN_GAP_M + self.DESIRED_GAP_S * speed
            if gap < desired:
                # close the gap deficit over the horizon, bounded by comfort
                deficit = desired - gap
                target = max(0.0, speed - min(self.MAX_DECEL * obs.horizon_s,
                                              deficit / max(0.5, obs.horizon_s)))

        out, x, y, th, v = [], 0.0, 0.0, 0.0, speed
        n = obs.n_steps
        for k in range(n):
            v += (target - speed) / n            # linear ramp to the target speed
            th += yaw_rate * obs.dt_s
            x += v * obs.dt_s * math.cos(th)
            y += v * obs.dt_s * math.sin(th)
            out.append((x, y))
        return out


class Way:
    """A path of (x, y) points, addressed by the distance along it. It goes on straight at both ends: what lies
    before its first point has a distance below zero."""

    def __init__(self, points: Sequence[Tuple[float, float]]):
        self.points = [points[0]]
        for p in points[1:]:
            if math.dist(p, self.points[-1]) > 1e-6:
                self.points.append(p)
        if len(self.points) == 1:
            self.points.append((self.points[0][0] + 1.0, self.points[0][1]))
        pairs = list(zip(self.points, self.points[1:]))
        self.headings = [math.atan2(b[1] - a[1], b[0] - a[0]) for a, b in pairs]
        self.along = [0.0]
        for a, b in pairs:
            self.along.append(self.along[-1] + math.dist(a, b))

    def at(self, along: float) -> Tuple[float, float]:
        i = 0
        while i < len(self.headings) - 1 and along > self.along[i + 1]:
            i += 1
        rest, (x, y), heading = along - self.along[i], self.points[i], self.headings[i]
        return x + rest * math.cos(heading), y + rest * math.sin(heading)

    def locate(self, x: float, y: float) -> Tuple[float, float, float]:
        """(distance along, distance to the left, heading of the way) of the place closest to a point."""
        best = None
        for i, ((ax, ay), heading) in enumerate(zip(self.points, self.headings)):
            c, s = math.cos(heading), math.sin(heading)
            ahead, aside = c * (x - ax) + s * (y - ay), c * (y - ay) - s * (x - ax)
            inside = ahead if i == 0 else max(0.0, ahead)
            if i < len(self.headings) - 1:
                inside = min(inside, self.along[i + 1] - self.along[i])
            distance = math.hypot(ahead - inside, aside)
            if best is None or distance < best[0]:
                best = (distance, self.along[i] + inside, aside, heading)
        return best[1:]

    def limit(self, along: float, free: float, sideways: float = 2.0, braking: float = 1.5) -> float:
        """How fast to go at a place, so that no bend ahead is taken with more than `sideways` m/s^2
        and none is braked for with more than `braking`."""
        for i in range(1, len(self.headings)):
            turn = abs(math.remainder(self.headings[i] - self.headings[i - 1], 2 * math.pi))
            ahead = self.along[i] - along
            if turn > 1e-3 and ahead > -3.0:
                bend = 2 * turn / (self.along[i + 1] - self.along[i - 1])
                free = min(free, math.sqrt(sideways / bend + 2 * braking * max(0.0, ahead)))
        return free


def follow_path(path: Sequence[Tuple[float, float]], speed: float, n_steps: int, dt_s: float, free: float,
                obstacle: Callable[[float, float, float], Optional[Tuple[float, float]]],
                end: float = math.inf) -> List[Tuple[float, float]]:
    """A plan along a path in the vehicle frame, for a vehicle at (0, 0) that faces along x.

    It steers for a point ahead on the path, as far away as it drives in a second, goes at most
    `free` and slower in bends, and keeps its distance to `obstacle(t, along, speed)`: (gap ahead
    of the front bumper, speed) of whatever is in the way then, or None. It stops at `end`, so far
    along the path."""
    way, parts = Way(path), max(1, round(dt_s / 0.1))
    step, x, y, yaw, out = dt_s / parts, 0.0, 0.0, 0.0, []
    for k in range(n_steps * parts):
        along = way.locate(x, y)[0]
        a = 1.5 * (1.0 - (speed / max(0.1, way.limit(along, free))) ** 4)
        ahead = obstacle(k * step, along, speed)
        if ahead is not None:
            gap, going = ahead
            wanted = 4.0 + max(0.0, 1.4 * speed + speed * (speed - going) / (2 * math.sqrt(1.5 * 2.5)))
            a -= 1.5 * (wanted / max(gap, 0.1)) ** 2
        left = end - along
        if speed * speed > 2 * 1.5 * left:                          # brake no harder than it has to
            a = min(a, -min(2.5, speed * speed / (2 * left)) if left > 0 else -2.5)
        faster = max(0.0, speed + max(-7.0, a) * step)
        tx, ty = way.at(along + max(5.0, speed))
        dx, dy = tx - x, ty - y
        bend = 2.0 * (math.cos(yaw) * dy - math.sin(yaw) * dx) / (dx * dx + dy * dy)
        moved, speed = 0.5 * (speed + faster) * step, faster
        turned = max(-0.2, min(0.2, bend)) * moved                  # no turn tighter than 5 m
        x, y, yaw = x + moved * math.cos(yaw + turned / 2), y + moved * math.sin(yaw + turned / 2), yaw + turned
        if (k + 1) % parts == 0:
            out.append((x, y))
    return out


class RouteIDM(Policy):
    """Follows the route to its end and stops there, keeps its distance to what is in its lane, and lets those
    pass who will be in it when it gets there. Everybody is expected to go on as they do now, but for those behind
    it in its lane: they have to keep their distance, and it does not brake for them.

    The strongest of the policies here that learn nothing, and the only one that can drive
    through a bend in closed loop: the others know the road from what the vehicle did so far."""
    name = "route_idm"
    FREE_MPS = 11.0             # its speed on a free road, unless the vehicle has been faster
    HALF_LANE_M = 0.4           # room it wants on each side of the vehicle
    BEFORE_S, AFTER_S = 1.5, 1.0    # nobody may be in the lane so long before and after it passes

    def plan(self, obs):
        if obs.route is None:
            raise ValueError("route_idm needs a route")
        e = obs.ego_state
        c, s = math.cos(e.yaw), math.sin(e.yaw)

        def turn(x, y):
            return c * x + s * y, c * y - s * x

        way = Way([turn(x - e.x, y - e.y) for x, y in obs.route] or [(0.0, 0.0)])
        past = [(0.0, 0.0)]
        for q in reversed(obs.ego_history):
            place = turn(q.x - e.x, q.y - e.y)
            if math.dist(place, past[-1]) >= 2.0:
                past.append(place)
        road = Way([*past[:0:-1], *way.points])             # the way it has come, and the route
        so_far = road.along[-1] - way.along[-1]
        end = math.inf
        if len(obs.route) < ROUTE_POINTS:                   # it ends, somewhere before the next point would have been
            end = sum(map(math.dist, obs.route, obs.route[1:])) + (ROUTE_LENGTH_M / ROUTE_POINTS / 2 if obs.route else 0.0)
        speed = math.hypot(e.vx, e.vy)
        front = obs.ego_center + obs.ego_length / 2
        others, bumper = [], way.locate(0.0, 0.0)[0] + front
        for track in obs.agent_history.values():
            b = track[-1]
            if obs.t0_us - b.t_us > ReactiveIDM.MAX_BOX_AGE_US:
                continue
            before = next((q for q in reversed(track[:-1]) if b.t_us - q.t_us >= 300_000), track[0])
            age = max(1e-3, (b.t_us - before.t_us) / 1e6)
            vx, vy = turn((b.x - before.x) / age, (b.y - before.y) / age)
            along, aside, heading = road.locate(*turn(b.x - e.x, b.y - e.y))
            along -= so_far
            across = b.yaw - e.yaw - heading
            cos_, sin_ = abs(math.cos(across)), abs(math.sin(across))
            half = (cos_ * b.length + sin_ * b.width) / 2
            room = (sin_ * b.length + cos_ * b.width) / 2 + obs.ego_width / 2 + self.HALF_LANE_M
            if along + half < bumper and abs(aside) < room:
                continue                                    # follows the vehicle
            others.append((along, aside, vx * math.cos(heading) + vy * math.sin(heading),
                           vy * math.cos(heading) - vx * math.sin(heading), half, room))

        def obstacle(t, along, going):
            closest = None
            for at, aside, onward, sideward, half, room in others:
                middle = at + onward * t
                if middle < along + obs.ego_center:         # beside or behind the vehicle
                    continue
                gap = middle - half - along - front
                there = t + max(0.0, gap) / max(going, 2.0)
                sides = sorted((aside + sideward * u for u in
                                (max(0.0, there - self.BEFORE_S), there + self.AFTER_S)))
                if sides[0] < room and sides[1] > -room and (closest is None or gap < closest[0]):
                    closest = (gap, max(0.0, onward))
            return closest

        fastest = max(math.hypot(q.vx, q.vy) for q in obs.ego_history)
        return follow_path(way.points, speed, obs.n_steps, obs.dt_s, max(self.FREE_MPS, fastest), obstacle, end)


class ReplayHuman(Policy):
    """ORACLE. Replays the recorded future — deliberately bypasses the Observation.

    This is the evaluator's calibration reference and a self-test: it must score
    close to 1.0. It is not a baseline to compare models against, and the evaluator
    marks it `is_oracle` so it cannot be mistaken for one in results.
    """
    name = "replay_human"
    is_oracle = True
    needs_scenario = True       # the ONLY policy granted the full Scenario

    def plan(self, obs, scenario):
        return scenario.future_egoframe(obs.t0_us, obs.n_steps, obs.dt_s)


BUILTIN = {p.name: p for p in (Stationary, ConstantVelocity, ConstantTurnRate,
                               ReactiveIDM, RouteIDM, ReplayHuman)}


def load(spec: str) -> Policy:
    """The policy with this name in BUILTIN, or `module:Class` from anywhere on Python's path."""
    if spec in BUILTIN:
        return BUILTIN[spec]()
    if ":" not in spec:
        raise SystemExit(f"unknown policy '{spec}'; builtins: {sorted(BUILTIN)}, or use module:Class")
    module, name = spec.split(":", 1)
    return getattr(importlib.import_module(module), name)()
