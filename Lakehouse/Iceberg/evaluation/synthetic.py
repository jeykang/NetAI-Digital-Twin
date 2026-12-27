#!/usr/bin/env python3
"""A dataset that is computed, not recorded: short drives on simple roads among scripted traffic.

It runs every part of the evaluation where there is neither a recording nor a GPU, as in CI, on
cases whose answer is known. Each clip has everything a policy can ask for: ego motion, boxes of
the other road users, a route, road edges, and a camera with drawn images (stand_in.py). A score
on it says that the evaluation works and how a policy handles these five situations. It says
nothing about real traffic.

  lead       follows a car that drives a little slower and not evenly
  braking    the car ahead brakes to a stop or to walking pace
  standing   two cars stand in the lane
  crossing   a car or a pedestrian crosses right when the ego would get there
  bend       the road turns by 50 to 100 degrees: to the left with oncoming traffic, or to the
             right with a car far ahead

Every third clip has a car behind the ego, so that braking harder than the recorded driver has
someone run into it. The recorded driver brakes for all of this in time, stays in the lane and
is comfortable: `replay_human` scores 1.0.

All numbers follow from the id of the clip and VERSION, and are rounded, so that every machine
builds the same clips and the hash of a suite made of them is the same everywhere.
"""
from __future__ import annotations

import math
import random
from bisect import bisect_right
from functools import lru_cache
from typing import Callable, List, Optional, Sequence, Tuple

from scenario import AgentBox, Camera, ClipInfo, EgoState, Scenario

VERSION = 1                     # raise it when anything below changes what a clip contains
KINDS = ("lead", "braking", "standing", "crossing", "bend")
CLIPS_PER_KIND = 12
START_US = 1_000_000            # clips do not start at 0, as recordings do not
SECONDS, RATE_HZ = 20.0, 10     # length of a clip; rate of poses, boxes and images
LANE_M, SHOULDER_M = 3.5, 0.75  # one lane in each direction, the ego drives in the right one
LENGTH, WIDTH, CENTER = 4.87, 2.12, 1.4     # the ego; its pose is the rear axle
CAR, PERSON = (4.6, 1.9, "automobile"), (0.6, 0.6, "person")
STEP_S = 0.02                   # step of the simulation behind a clip

# Looks ahead from behind the windscreen: 90 degrees wide, x right, y down, z into the image.
FRONT = Camera("camera_front", 640, 360, 320.0, 320.0, 320.0, 180.0, (1.6, 0.0, 1.5), (-0.5, 0.5, -0.5, 0.5))


class Road:
    """The middle of the ego's lane as a curve, addressed by the distance along it. The ego starts
    at 0; there is road behind it as well."""
    STEP_M = 0.5
    BEHIND_M, AHEAD_M = 80.0, 460.0

    def __init__(self, curvature: Callable[[float], float], x: float, y: float, heading: float):
        self._places = [(x, y, heading)]
        for i in range(int((self.BEHIND_M + self.AHEAD_M) / self.STEP_M)):
            x, y, heading = self._places[-1]
            turn = curvature((i + 0.5) * self.STEP_M - self.BEHIND_M) * self.STEP_M
            self._places.append((x + self.STEP_M * math.cos(heading + turn / 2),
                                 y + self.STEP_M * math.sin(heading + turn / 2), heading + turn))

    def at(self, along: float, aside: float = 0.0) -> Tuple[float, float, float]:
        """(x, y, heading) at a distance along the road and to the left of the ego's lane."""
        f = max(0.0, min(len(self._places) - 1.001, (along + self.BEHIND_M) / self.STEP_M))
        a, b, f = self._places[int(f)], self._places[int(f) + 1], f % 1.0
        x, y, heading = (p + f * (q - p) for p, q in zip(a, b))
        return x - aside * math.sin(heading), y + aside * math.cos(heading), heading

    def line(self, start: float, end: float, aside: float = 0.0, step: float = 2.0) -> List[Tuple[float, float]]:
        n = int((end - start) / step)
        return [tuple(round(v, 4) for v in self.at(start + i * step, aside)[:2]) for i in range(n + 1)]


def _follow(speed: float, gap: float, ahead: float, free: float) -> float:
    """Acceleration of a driver at `speed` with a car going `ahead` in front of it, `gap` metres
    away, who would like to go `free` (the intelligent driver model, IDM)."""
    wanted = 4.0 + max(0.0, 1.4 * speed + speed * (speed - ahead) / (2 * math.sqrt(1.5 * 2.0)))
    return 1.5 * (1.0 - (speed / max(free, 0.1)) ** 4 - (wanted / max(gap, 0.1)) ** 2)


def _drive(start: float, speed: float, wish: Callable[[float, float, float], float]) -> List[tuple]:
    """(distance, speed, acceleration) every STEP_S under wish(t, distance, speed), an acceleration
    that takes a driver a moment to reach."""
    states, along, a = [], start, 0.0
    for i in range(int(SECONDS / STEP_S) + 1):
        states.append((along, speed, a))
        a += (max(-3.8, min(0.7, wish(i * STEP_S, along, speed))) - a) * STEP_S / 0.35
        faster = max(0.0, speed + a * STEP_S)
        a = 0.0 if faster == 0.0 else a
        along, speed = along + 0.5 * (speed + faster) * STEP_S, faster
    return states


def _at(states: Sequence[tuple], t: float) -> tuple:
    return states[min(len(states) - 1, int(round(t / STEP_S)))]


class _Script:
    """What happens in one clip, before it is turned into poses and boxes."""

    def __init__(self, clip_id: str):
        kind, number = clip_id.rsplit("-", 1)
        self.kind, i = kind, int(number)
        rng = random.Random(f"{VERSION}:{clip_id}")
        self.speed = v = rng.uniform(8.0, 13.0)
        self.turn, self.bend = None, None
        if kind == "bend":
            radius, angle = rng.uniform(28.0, 55.0), math.radians(rng.uniform(50.0, 100.0))
            begin, ramp = v * rng.uniform(6.0, 8.0), 8.0
            self.turn = "left" if i % 2 else "right"
            self.bend = (begin, ramp, begin + radius * angle, (1 if i % 2 else -1) / radius)
        self.road = Road(self.curvature, rng.uniform(-300, 300), rng.uniform(-300, 300),
                         rng.uniform(-math.pi, math.pi))
        self.boxes: List[tuple] = []        # (track id, (length, width, label), t -> (x, y, yaw))
        ahead: Optional[Callable[[float], tuple]] = None        # t -> (rear bumper, speed)

        if kind in ("lead", "braking"):
            first = LENGTH / 2 + CENTER + CAR[0] / 2 + rng.uniform(16.0, 30.0)
            if kind == "lead":
                slower, sway, period = v * rng.uniform(0.75, 0.95), rng.uniform(0.5, 1.5), rng.uniform(8.0, 14.0)
                lead = _drive(first, slower, lambda t, s, u: 4 * (
                    slower + sway * math.sin(2 * math.pi * t / period) - u))
            else:
                when, hard = rng.uniform(6.0, 9.0), rng.uniform(2.5, 3.8)
                end = 0.0 if i % 4 else 1.5
                lead = _drive(first, v, lambda t, s, u: 0.0 if t < when else -hard if u > end + 0.2 else 0.0)
            self._car("lead", lambda t: self.road.at(_at(lead, t)[0]))
            ahead = lambda t: (_at(lead, t)[0] - CAR[0] / 2, _at(lead, t)[1])      # noqa: E731
        elif kind == "standing":
            place = v * rng.uniform(8.5, 12.0) + CENTER + LENGTH / 2 + CAR[0] / 2
            for k in range(2):
                self._car(f"standing-{k}", lambda t, s=place + 6.5 * k: self.road.at(s))
            ahead = lambda t: (place - CAR[0] / 2, 0.0)      # noqa: E731
        elif kind == "crossing":
            when = rng.uniform(8.5, 11.5)
            place = v * when + CENTER                       # where the middle of the ego would be then
            shape = CAR if i % 2 else PERSON
            pace = rng.uniform(5.0, 9.0) if i % 2 else rng.uniform(1.3, 1.8)
            side = 1.0 if (i // 2) % 2 else -1.0            # comes from the left, or from the right
            slant = rng.uniform(-0.15, 0.15)
            when += rng.uniform(-0.15, 0.15)
            x, y, heading = self.road.at(place)
            course = heading - side * (math.pi / 2 + slant)
            self.boxes.append(("crossing", shape, lambda t: (
                x + pace * (t - when) * math.cos(course), y + pace * (t - when) * math.sin(course), course)))
            clear = when + (LANE_M / 2 + shape[0] / 2 + 0.3) / pace
            stop = place - shape[1] / 2 - 1.5
            # The driver sees it five seconds into the clip, and goes on once the lane is free.
            ahead = lambda t: (stop, 0.0) if 5.0 <= t < clear else (1e6, 0.0)      # noqa: E731
        elif self.turn == "right":
            far = _drive(rng.uniform(40.0, 50.0), v, lambda t, s, u: 4 * (self._free(s, v) - u))
            self._car("far", lambda t: self.road.at(_at(far, t)[0]))
            ahead = lambda t: (_at(far, t)[0] - CAR[0] / 2, _at(far, t)[1])      # noqa: E731
        else:
            ahead = lambda t: (1e6, 0.0)      # noqa: E731

        def wish(t, along, speed):
            bumper, going = ahead(t)
            return _follow(speed, bumper - along - CENTER - LENGTH / 2, going, self._free(along, v))

        self.ego = _drive(0.0, v, wish)
        if i % 3 == 0:
            behind = _drive(-rng.uniform(14.0, 20.0) - CAR[0], v, lambda t, s, u: _follow(
                u, _at(self.ego, t)[0] + CENTER - LENGTH / 2 - s - CAR[0] / 2, _at(self.ego, t)[1], 1.1 * v))
            self._car("behind", lambda t: self.road.at(_at(behind, t)[0]))
        # Not where the road turns right: the time to collision takes both cars to go straight on,
        # and there it counts an oncoming car against any driver, the recorded one included.
        if self.turn == "left" or kind != "bend" and i % 3 == 1:
            meet = rng.uniform(7.0, 10.0)                   # when the first one passes the ego
            for k in range(2):
                pace = rng.uniform(6.0, 9.0)
                self._car(f"oncoming-{k}", lambda t, k=k, pace=pace, first=_at(self.ego, meet)[0]: self._oncoming(
                    first + 25.0 * k + pace * (meet - t)))

    def curvature(self, along: float) -> float:
        """Of the road, in 1/m, positive to the left. It grows over the first metres of a bend."""
        if self.bend is None:
            return 0.0
        begin, ramp, end, most = self.bend
        return most * max(0.0, min(1.0, (along - begin) / ramp, (end + ramp - along) / ramp))

    def _free(self, along: float, wish: float) -> float:
        """How fast the driver would like to go with nobody ahead: through a bend with 2 m/s^2 to
        the side, for which braking with 1.5 m/s^2 is enough."""
        for i in range(0, 60, 2):
            bend = abs(self.curvature(along + i))
            if bend > 1e-3:
                wish = min(wish, math.sqrt(2.0 / bend + 2 * 1.5 * i))
        return wish

    def _car(self, track: str, place: Callable[[float], tuple]):
        self.boxes.append((track, CAR, place))

    def _oncoming(self, along: float) -> tuple:
        x, y, heading = self.road.at(along, LANE_M)
        return x, y, heading + math.pi


def _turn(angle: float) -> float:
    return round(math.remainder(angle, 2 * math.pi), 6)


class SyntheticAdapter:
    name = "synthetic"
    front_camera = FRONT.name

    def __init__(self, root: Optional[str] = None):
        self.root = root        # for what is computed about the clips. They themselves are not read from anywhere

    def list_clips(self) -> Sequence[str]:
        return [f"{kind}-{i:02d}" for kind in KINDS for i in range(1, CLIPS_PER_KIND + 1)]

    def clip_info(self, clip_id: str) -> ClipInfo:
        return ClipInfo(drive_id=clip_id)

    def load(self, clip_id: str) -> Optional[Scenario]:
        return _build(clip_id) if clip_id in self.list_clips() else None

    def sensor_reader(self, clip_id: str, max_t_us: int) -> "SyntheticSensorReader":
        return SyntheticSensorReader(clip_id, max_t_us)


@lru_cache(maxsize=64)
def _build(clip_id: str) -> Scenario:
    script = _Script(clip_id)
    stamps = [(i / RATE_HZ, START_US + round(i * 1e6 / RATE_HZ)) for i in range(int(SECONDS * RATE_HZ) + 1)]
    ego = []
    for t, t_us in stamps:
        along, speed, a = _at(script.ego, t)
        x, y, heading = script.road.at(along)
        yaw = _turn(heading)
        ego.append(EgoState(
            t_us, round(x, 4), round(y, 4), yaw, round(speed * math.cos(yaw), 4), round(speed * math.sin(yaw), 4),
            qz=round(math.sin(yaw / 2), 7), qw=round(math.cos(yaw / 2), 7),
            ax=round(a, 4), ay=round(speed * speed * script.curvature(along), 4)))
    agents = {}
    for track, (length, width, label), place in script.boxes:
        agents[track] = [AgentBox(t_us, track, round(x, 4), round(y, 4), _turn(yaw), length, width, label)
                         for t, t_us in stamps for x, y, yaw in (place(t),)]
    road = script.road
    span = (-20.0, Road.AHEAD_M - 20.0)
    return Scenario(
        clip_id=clip_id, dataset=SyntheticAdapter.name, ego=ego, agents=agents,
        ego_length=LENGTH, ego_width=WIDTH, ego_center=CENTER,
        meta={"kind": script.kind, "turn": script.turn, "n_tracks": len(agents)},
        sensor_factory=SyntheticSensorReader, sensor_span_fn=_span,
        route=road.line(*span), cameras={FRONT.name: FRONT},
        road_edges=[road.line(*span, aside=aside) for aside in
                    (1.5 * LANE_M + SHOULDER_M, -0.5 * LANE_M - SHOULDER_M)])


def _span() -> Tuple[int, int]:
    return START_US, START_US + int(SECONDS * 1e6)


class SyntheticSensorReader:
    """Draws the images of a clip, one at every pose, bounded to `max_t_us`."""

    def __init__(self, clip_id: str, max_t_us: int):
        self.clip_id, self.max_t_us = clip_id, max_t_us

    def available(self) -> Sequence[str]:
        return (FRONT.name,)

    def frame_times(self, camera: str, t_us: Sequence[int]) -> List[int]:
        if camera != FRONT.name:
            raise KeyError(f"there is no {camera}, only {self.available()}")
        if any(t > self.max_t_us for t in t_us):
            raise ValueError(f"{camera}: request past decision time {self.max_t_us}")
        stamps = [e.t_us for e in _build(self.clip_id).ego]
        found = [bisect_right(stamps, t) - 1 for t in t_us]
        return [] if min(found) < 0 else [stamps[i] for i in found]

    def frames(self, camera: str, t_us: Sequence[int]):
        import stand_in

        sc = _build(self.clip_id)
        out = []
        for t in self.frame_times(camera, t_us):
            e = sc.ego_at(t)
            boxes = [b for track in sc.agents.values() for b in track if b.t_us == t]
            out.append(stand_in.draw(sc.cameras[camera], (e.x, e.y, e.z), (e.qx, e.qy, e.qz, e.qw),
                                     sc.road_edges, boxes))
        return out
