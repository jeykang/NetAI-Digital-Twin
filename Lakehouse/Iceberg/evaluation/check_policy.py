#!/usr/bin/env python3
"""The input check of a driving policy: does it get what its sheet says, and does it read it as it is meant?

A wrong input raises no error. A policy that takes its speed for the one of another moment still plans, only
badly, and nothing in a score says why. So it is asked for plans in small scenes that are computed here,
through the same server and the same code as in a run, and one thing is changed at a time:

  plans       it returns a plan with all its points
  seed        the same question gives the same plan, and another seed another one only if its sheet says so
  axes        another place, direction, clock or clip name gives the same plan: it reads nothing in the world's axes
              that is meant in the vehicle's, or the other way round
  input ...   what its sheet names reaches it: with something else in its place the plan is another one. Asked for the
              newest and the oldest image of every camera, the last sweep of the lidar, boxes, route and motion
  sheet       what its sheet does not name changes nothing
  speed       the plan goes on with the speed at the decision, also while that changes
  command     at a crossing, left is left
  tracks      a slower car ahead makes the plan shorter, and the same car behind, beside or across the bend does not
  sample      for examples of its authors it returns the plan of their code

The first ones hold for whatever plans. "speed", "command" and "tracks" expect sensible driving, and the scenes are
drawings: a network that was trained on photographs need not make sense of them. If neither what is meant
nor a mistake explains its plans, the answer is "not measured" (findings.py).

Images in the wrong order, scaling or colours reach a policy as well, and no plan looks wrong for it. Only examples
of its authors show that (write_sample).
"""
from __future__ import annotations

import dataclasses
import glob
import json
import math
import os
import statistics
import time
import traceback
from functools import lru_cache, partial
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

import provenance
import registry
from findings import FAILED, NOT_APPLICABLE, NOT_MEASURED, PASSED, PROMISED, finding, in_order, settle
from frames import Frame, heading, turned
from policies import NoPlan
from scenario import HISTORY_S, AgentBox, Camera, EgoState, Observation, route_ahead
from synthetic import CAR, CENTER, FRONT, LANE_M, LENGTH, SHOULDER_M, WIDTH, Road

SAME_M = 0.1                    # plans that are nowhere further apart are the same one
NOTHING_M = 1e-6                # and these have not even noticed what was changed
SEEDS = 6                       # so many pairs of plans tell a different plan from a different throw of the dice
POSES_HZ, SWEEPS_HZ, SIMULATED_HZ = 10, 10, 10       # the last one is of the images in closed loop
CROSSING_M, CORNER_M = 6.0, 8.0     # to the crossing road, and the radius of the turn into it
SAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "user_data", "samples")


# ── the scenes ───────────────────────────────────────────────────────────────────────────

@dataclasses.dataclass(frozen=True)
class World:
    """A road with cars, and how the ego came along it. At the decision it is at (0, 0) and looks along x. Seconds
    count from there, so they are negative."""
    speed: float = 8.0          # of the ego at the decision
    change: float = 0.0         # of its speed in the two seconds before, in m/s^2
    bend: float = 0.0           # of the road, in 1/m, positive to the left
    cars: Tuple[Tuple[float, float, float], ...] = ()       # (metres ahead, metres to the left, speed) at the decision
    crossing: bool = False      # the road meets another one

    def place(self, along: float, aside: float = 0.0) -> Tuple[float, float, float]:
        """(x, y, heading) at a distance along the ego's lane."""
        road, (x0, y0, turn) = _road(self.bend)
        x, y, course = road.at(along, aside)
        (x, y), = _seen_from((x0, y0, turn), [(x, y)])
        return float(x), float(y), course - turn

    def ego(self, s: float) -> Tuple[float, float, float]:
        """(metres along the road, speed, acceleration) at a time."""
        late = max(s, -HISTORY_S)
        along, speed = self.speed * late + self.change * late ** 2 / 2, self.speed + self.change * late
        return along + speed * (s - late), speed, self.change if s >= -HISTORY_S else 0.0

    def boxes(self, s: float) -> List[Tuple[float, float, float]]:
        """(x, y, heading) of the cars at a time. One with a negative speed comes the other way."""
        places = [(*self.place(ahead + speed * s, aside), speed) for ahead, aside, speed in self.cars]
        return [(x, y, yaw + (math.pi if speed < 0 else 0.0)) for x, y, yaw, speed in places]

    def edges(self) -> List[List[Tuple[float, float]]]:
        """Both edges of the road, with as many points each (stand_in.draw)."""
        left, right = 1.5 * LANE_M + SHOULDER_M, -0.5 * LANE_M - SHOULDER_M
        if not self.crossing:
            return [[self.place(along, aside)[:2] for along in range(-20, 91, 2)] for aside in (left, right)]
        near, far, out = CROSSING_M, CROSSING_M + 2 * CORNER_M - 2.0, 60.0
        return [_fine([(-20.0, aside), (near, aside), (near, aside + side * out), (far, aside + side * out), (far, aside), (90.0, aside)])
                for aside, side in ((left, 1), (right, -1))]


@lru_cache(maxsize=None)
def _road(bend: float) -> Tuple[Road, tuple]:
    road = Road(lambda along: bend, 0.0, 0.0, 0.0)
    return road, road.at(0.0)


def _seen_from(pose: Tuple[float, float, float], points) -> np.ndarray:
    return Frame((*pose[:2], 0.0), heading(pose[2])).into([(x, y, 0.0) for x, y in points])[:, :2]


def _fine(corners: Sequence[Tuple[float, float]], pieces: int = 30) -> List[Tuple[float, float]]:
    return [(a[0] + k / pieces * (b[0] - a[0]), a[1] + k / pieces * (b[1] - a[1])) for a, b in zip(corners, corners[1:])
            for k in range(pieces)] + [corners[-1]]


@lru_cache(maxsize=None)
def _way(turn: str) -> List[Tuple[float, float]]:
    """The way across the crossing: "left", "straight" or "right"."""
    side = {"left": 1, "straight": 0, "right": -1}[turn]
    points = [(float(x), 0.0) for x in np.arange(0.0, CROSSING_M, 1.0)]
    for angle in np.linspace(0.0, math.pi / 2, 13) if side else ():
        points.append((CROSSING_M + CORNER_M * math.sin(angle), side * CORNER_M * (1 - math.cos(angle))))
    x, y = points[-1]
    return points + [(x, y + side * k) if side else (x + k, y) for k in range(5, 120, 5)]


@dataclasses.dataclass(frozen=True)
class Given:
    """What a policy is given for one decision. All parts are usually of the same world. Each can be exchanged alone."""
    motion: World
    boxes: World
    shown: World                # by cameras and lidar
    cloud: World                # by the last sweep of the lidar
    route: Optional[str] = "road"   # along the road, or one of _way()
    negative: Optional[Tuple[str, float]] = None        # this image is shown as a negative: (camera, seconds back)


def given(world: World, **other) -> Given:
    return dataclasses.replace(Given(world, world, world, world), **other)


@dataclasses.dataclass(frozen=True)
class Place:
    """Where in the world of a dataset, and when, a scene takes place."""
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    yaw: float = 0.0
    t0_us: int = 20_000_000
    clip: str = "input-check"


HOME = Place()
ELSEWHERE = {"place": {"x": 3120.0, "y": -1480.0, "z": 42.0}, "direction": {"yaw": math.radians(215.0)},
             "clock": {"t0_us": 1_790_000_000_000_000}, "clip name": {"clip": "another-one"}}
CAR_AHEAD = (15.0, 0.0, 4.0)
ROAD = World()
# Something of everything, and cars on all sides: whatever a policy takes for ahead, there is one. The numbers are not round, so that
# nothing lies exactly on a limit at which a rule decides otherwise. Then the last digit of a place would decide.
FULL = World(speed=7.13, change=-0.97, bend=0.0207, cars=(
    (15.31, 0.07, 4.09), (31.67, 1.03 * LANE_M, -7.19), (-13.83, -0.11, 7.31), (1.27, 1.37 * LANE_M, 6.89), (0.61, -1.29 * LANE_M, 7.03)))
SPEEDS = (World(4.0), World(8.0), World(12.0), World(8.0, -3.0), World(5.0, -3.5), World(8.0, 2.5), World(11.0, 3.0))


# ── what the sensors see in it ───────────────────────────────────────────────────────────

def cameras_of(sheet: dict, data: dict, converted: Optional[Dict[str, dict]] = None) -> Dict[str, Tuple[Camera, float]]:
    """{name: (camera, images a second)}: what the policy sees through in a run on the dataset with the sheet `data`. If its images are
    `converted` (registry.match), there are as many as of the slowest camera that they are made from."""
    described = sheet["needs"]["camera_set"] or data["camera_set"]
    known, there = registry.camera_set(described) if described else {}, data["cameras"]
    return {name: (known.get(name) or camera_of(name, there[name]),
                   min((there[source]["hz"] for source in ([part["camera"] for part in converted[name]["from"]] if converted else [name])
                        if source in there), default=SIMULATED_HZ)) for name in sheet["needs"]["cameras"]}


def camera_of(name: str, form: dict) -> Camera:
    """A camera of a dataset's sheet. Where it sits on the vehicle, the sheet does not say."""
    turn = math.radians(registry.LOOKS_DEG[form["looks"]])
    f = form["width"] / 2 / math.tan(math.radians(min(form["view_deg"], 150.0)) / 2)
    return Camera(name, form["width"], form["height"], f, f, form["width"] / 2, form["height"] / 2,
                  (0.3 + 1.3 * math.cos(turn), 0.8 * math.sin(turn), 1.5), turned(heading(turn), FRONT.rotation))


def _others(world: World, s: float, label: str) -> List[AgentBox]:
    return [AgentBox(0, str(k), x, y, yaw, *CAR[:2], label) for k, (x, y, yaw) in enumerate(world.boxes(s))]


@lru_cache(maxsize=64)
def picture(world: World, camera: Camera, s: float, label: str) -> np.ndarray:
    import stand_in                     # needs OpenCV

    x, y, yaw = world.place(world.ego(s)[0])
    return stand_in.draw(camera, (x, y, 0.0), heading(yaw), world.edges(), _others(world, s, label))


@lru_cache(maxsize=16)
def sweep(world: World, s: float) -> np.ndarray:
    """What a lidar on the roof measures: where its beams meet the road or a car, in the frame of the vehicle."""
    eye = np.array([1.2, 0.0, 1.9])
    around, down = np.meshgrid(np.linspace(-math.pi, math.pi, 900, endpoint=False), np.radians(np.linspace(-25.0, 3.0, 40)))
    beams = np.stack([np.cos(down) * np.cos(around), np.cos(down) * np.sin(around), np.sin(down)], -1).reshape(-1, 3)
    with np.errstate(divide="ignore"):
        far = np.where(beams[:, 2] < 0, -eye[2] / beams[:, 2], np.inf)
    ego = world.place(world.ego(s)[0])
    for x, y, yaw in world.boxes(s):
        (cx, cy), = _seen_from(ego, [(x, y)])
        box = Frame((cx, cy, 0.75), heading(yaw - ego[2]))
        start, ray, half = box.into([eye])[0], beams @ box.matrix, np.array([CAR[0] / 2, CAR[1] / 2, 0.75])
        with np.errstate(divide="ignore", invalid="ignore"):
            sides = np.stack([(-half - start) / ray, (half - start) / ray])
        enter, leave = sides.min(0).max(1), sides.max(0).min(1)
        far = np.where((enter < leave) & (enter > 0), np.minimum(far, enter), far)
    hit = far < 80.0
    return (eye + far[hit, None] * beams[hit]).astype(np.float32)


class Shown:
    """The cameras and the lidar that the sheet of the policy names, in this scene, as a SensorReader."""

    def __init__(self, scene: Given, cameras: Dict[str, Camera], hz: Dict[str, float], lidar: bool, label: str, t0_us: int):
        self.scene, self.cameras, self.hz, self.has_lidar, self.label, self.max_t_us = scene, cameras, hz, lidar, label, t0_us

    def available(self) -> Sequence[str]:
        return list(self.cameras)

    def _back(self, t_us: Sequence[int], hz: float) -> List[int]:
        """How many images or sweeps before the last one those are that were there at these times."""
        if any(t > self.max_t_us for t in t_us):
            raise ValueError(f"request past decision time {self.max_t_us}")
        return [math.ceil((self.max_t_us - t) * hz / 1e6 - 1e-3) for t in t_us]

    def frame_times(self, camera: str, t_us: Sequence[int]) -> List[int]:
        if camera not in self.cameras:
            raise LookupError(f"its sheet does not name {camera}")
        return [self.max_t_us - round(k * 1e6 / self.hz[camera]) for k in self._back(t_us, self.hz[camera])]

    def frames(self, camera: str, t_us: Sequence[int]) -> List[np.ndarray]:
        out, (other, back) = [], self.scene.negative or (None, 0.0)
        for age in ((self.max_t_us - t) / 1e6 for t in self.frame_times(camera, t_us)):
            image = picture(self.scene.shown, self.cameras[camera], -age, self.label)
            out.append(255 - image if camera == other and abs(age - back) < 0.7 / self.hz[camera] else image)
        return out

    def lidar(self, t_us: int) -> np.ndarray:
        if not self.has_lidar:
            raise LookupError("its sheet does not name a lidar")
        back, = self._back([t_us], SWEEPS_HZ)
        return sweep(self.scene.shown if back else self.scene.cloud, -back / SWEEPS_HZ)


# ── asking ───────────────────────────────────────────────────────────────────────────────

class Asker:
    """Puts scenes to a policy as the evaluator would, and remembers the plans."""

    def __init__(self, policy, sheet: dict, asked: dict, cameras: Dict[str, Tuple[Camera, float]], car: str):
        """`policy` is one of this process or a policy_client.RemotePolicy. `cameras` are as from cameras_of(), `car` is
        what the dataset calls a car."""
        self.policy, self.sheet, self.asked, self.car = policy, sheet, asked, car
        named = {name: cameras[name] for name in sheet["needs"]["cameras"]}
        self.cameras, self.hz = {n: camera for n, (camera, _) in named.items()}, {n: hz for n, (_, hz) in named.items()}
        self.learned = bool(sheet["trained_on"])
        self.took: List[float] = []
        self.why: Optional[str] = None          # there was no plan the last time
        self.scatter = 0.0                      # how far apart the plans for one and the same question were

    def observation(self, scene: Given, seed: int, at: Place) -> Observation:
        world, turn = Frame((at.x, at.y, at.z), heading(at.yaw)), at.yaw

        def out(x, y):
            (x, y, _), = world.out([(x, y, 0.0)])
            return float(x), float(y)

        past, history = range(-round(HISTORY_S * POSES_HZ), 1), []
        for s in (k / POSES_HZ for k in past):
            along, speed, change = scene.motion.ego(s)
            x, y, yaw = scene.motion.place(along)
            course = yaw + turn
            history.append(EgoState(at.t0_us + round(s * 1e6), *out(x, y), course, speed * math.cos(course), speed * math.sin(course),
                                    at.z, *heading(course), ax=change, ay=speed ** 2 * scene.motion.bend))
        boxes: Dict[str, List[AgentBox]] = {}
        for s in (k / POSES_HZ for k in past):
            for b in _others(scene.boxes, s, self.car):
                x, y = out(b.x, b.y)
                boxes.setdefault(b.track_id, []).append(dataclasses.replace(
                    b, t_us=at.t0_us + round(s * 1e6), x=x, y=y, yaw=b.yaw + turn))
        way = None
        if scene.route is not None:
            points = [scene.motion.place(along)[:2] for along in range(0, 100, 2)] if scene.route == "road" else _way(scene.route)
            way = route_ahead([out(x, y) for x, y in points], at.x, at.y)
        lidar = self.sheet["needs"]["lidar"]
        return Observation(
            clip_id=at.clip, dataset="", t0_us=at.t0_us, ego_history=history, agent_history=boxes, ego_length=LENGTH,
            ego_width=WIDTH, ego_center=CENTER, horizon_s=self.asked["horizon_s"], dt_s=self.asked["step_s"], seed=seed, route=way,
            cameras=self.cameras, sensors=Shown(scene, self.cameras, self.hz, lidar, self.car, at.t0_us) if self.cameras or lidar else None)

    def plan(self, scene: Given, seed: int = 1, at: Place = HOME) -> Optional[np.ndarray]:
        """The plan, or None if there is no usable one."""
        # The client would make the session's axes the vehicle's. AlpaSim does not, so neither does this when a scene
        # is turned: the vehicle then has the same heading in the session as in the world.
        client = self.policy if at.yaw != 0.0 and isinstance(getattr(self.policy, "start", None), tuple) else None
        if client:
            client.start = (35.0, -20.0, at.yaw)
        try:
            return self.ask(self.observation(scene, seed, at))
        finally:
            if client:
                client.start = (0.0, 0.0, 0.0)          # a run goes on with the same one

    def ask(self, observation: Observation) -> Optional[np.ndarray]:
        started, self.why = time.time(), None
        try:
            plan = self.policy.plan(observation)
        except NoPlan as error:
            if error.reason in (None, "clip_failed"):       # it has nothing to do with the policy
                raise
            self.why = str(error)
            return None
        except Exception as error:                          # of a policy in this process. The server prints its own
            traceback.print_exc()
            self.why = f"{type(error).__name__}: {error}"[:300]
            return None
        self.took.append(getattr(self.policy, "plan_s", None) or time.time() - started)
        try:
            plan = np.array([(float(x), float(y)) for x, y in plan or ()], float).reshape(-1, 2)[:observation.n_steps]
        except (TypeError, ValueError) as error:
            self.why = f"it is no list of points: {error}"
            return None
        if len(plan) < observation.n_steps or not np.isfinite(plan).all():
            self.why = f"{len(plan)} of {observation.n_steps} points" + ("" if np.isfinite(plan).all() else ", with values that are no numbers")
            return None
        return plan


def apart(a: Optional[np.ndarray], b: Optional[np.ndarray]) -> float:
    """The furthest that two plans are from each other. Without one of them, infinitely far: something has changed."""
    if a is None or b is None:
        return 0.0 if a is b else math.inf
    return float(np.hypot(*(a - b).T).max())


def _metres(distance: float) -> str:
    return "no plan at all" if math.isinf(distance) else f"a plan {distance:.2g} m away"


# ── the questions ────────────────────────────────────────────────────────────────────────

def _plans(ask: Asker) -> Optional[dict]:
    """A finding only if there is none to go on with."""
    for name, scene in (("on an empty road", given(ROAD)), ("on a road with other cars", given(FULL))):
        if ask.plan(scene) is None:
            return finding("plans", FAILED, f"no usable plan {name}: {ask.why}")
    return None


def _seed(ask: Asker) -> dict:
    scene, seeded = given(FULL), ask.sheet["seeded"]
    first = ask.plan(scene)
    ask.plan(given(ROAD), seed=2)
    again, other = ask.plan(scene), ask.plan(scene, seed=2)
    ask.scatter = apart(first, again)
    if seeded is False:
        return finding("seed", NOT_APPLICABLE, f"by its sheet it takes none. The same question gave {_metres(ask.scatter)}")
    if ask.scatter > SAME_M:
        return finding("seed", FAILED, f"the same question with the same seed gives {_metres(ask.scatter)}")
    if seeded is None and apart(first, other) > SAME_M:
        return finding("seed", FAILED, f"another seed gives {_metres(apart(first, other))}, but by its sheet it draws no numbers (seeded)")
    return finding("seed", PASSED, "the same question gives the same plan, " + (
        f"another seed {_metres(apart(first, other))}" if seeded else "whatever the seed"))


def _moves(ask: Asker, scene: Given, at: Place) -> Tuple[Optional[bool], float]:
    """(whether this place gives other plans than HOME, None if that cannot be told; how far they are apart). Where a
    policy draws numbers, a small change of a number can give it another plan. What the place does to it then
    shows in the mean over several seeds."""
    distance = apart(ask.plan(scene), ask.plan(scene, at=at))
    if distance <= SAME_M or ask.sheet["seeded"] is None or math.isinf(distance):
        return distance > SAME_M, distance
    pairs = [(ask.plan(scene, seed), ask.plan(scene, seed, at)) for seed in range(1, SEEDS + 1)]
    if any(p is None for pair in pairs for p in pair):
        return None, distance
    off = np.array([(b - a).ravel() for a, b in pairs])
    mean, error = np.abs(off.mean(0)), off.std(0, ddof=1) / math.sqrt(len(off))
    if ((mean > 0.5) & (mean > 5 * error)).any():
        return True, float(mean.max())
    return (False if mean.max() <= 0.5 else None), float(mean.max())


def _axes(ask: Asker) -> dict:
    scene, everything = given(FULL), Place(**{k: v for change in ELSEWHERE.values() for k, v in change.items()})
    differ, distance = _moves(ask, scene, everything)
    if differ is False:
        return finding("axes", PASSED, f"in another place, direction and time the plan is the same to within {max(distance, 0.01):.2f} m")
    alone = {name: _moves(ask, scene, dataclasses.replace(HOME, **change)) for name, change in ELSEWHERE.items()}
    guilty = [f"with another {name} it is {_metres(far)}" for name, (moved, far) in alone.items() if moved]
    if differ is None and not guilty:
        return finding("axes", NOT_MEASURED, f"its plans scatter too much to tell, {distance:.1f} m on average over {SEEDS} seeds")
    return finding("axes", FAILED, f"the plan of the same scene is not the same everywhere: "
                   f"{', '.join(guilty) or 'in another place, direction and time it is ' + _metres(distance)}")


def _inputs(ask: Asker) -> List[dict]:
    """Whether the plan changes with each input that the sheet names."""
    needs, scene, found = ask.sheet["needs"], given(FULL), []
    base = ask.plan(scene)
    empty = dataclasses.replace(FULL, cars=())

    def reaches(name: str, what: str, a: Optional[np.ndarray], b: Optional[np.ndarray]):
        distance = apart(a, b)
        if distance <= NOTHING_M:
            found.append(finding(f"input {name}", FAILED, f"{what} the plan is exactly the same: {name} does not reach it"))
        elif distance <= 2 * ask.scatter:
            found.append(finding(f"input {name}", NOT_MEASURED, f"{what} it is {_metres(distance)}, but so it is for the same question"))
        else:
            found.append(finding(f"input {name}", PASSED, f"{what} it is {_metres(distance)}"))

    for name, c in needs["cameras"].items():
        reaches(name, "with another image from the moment of the decision", base, ask.plan(dataclasses.replace(scene, negative=(name, 0.0))))
        if c["images"] > 1:
            back = (c["images"] - 1) * c["every_s"]
            reaches(f"{name} {back:g} s back", "with another image from that moment", base, ask.plan(
                dataclasses.replace(scene, negative=(name, back))))
    if needs["lidar"]:
        # Nothing on a car is as high as the sensor. A cloud that has stayed in its frame lies below the road then.
        reaches("lidar", "without the points of the cars", base, ask.plan(dataclasses.replace(scene, cloud=empty)))
    if needs["tracks"]:
        reaches("tracks", "without the cars", base, ask.plan(dataclasses.replace(scene, boxes=empty)))
    if needs["route"]:
        reaches("route", "to the right instead of the left", *(ask.plan(given(World(5.0, crossing=True), route=turn)) for turn in ("left", "right")))
    if needs["motion"]:
        reaches("motion", "4 m/s faster", base, ask.plan(dataclasses.replace(scene, motion=dataclasses.replace(FULL, speed=11.0))))
    return found


def _sheet(ask: Asker) -> dict:
    """Whether the plan changes with something that the sheet does not name."""
    needs, scene = ask.sheet["needs"], given(FULL)
    others = {"tracks": ("the boxes of the others", dataclasses.replace(scene, boxes=dataclasses.replace(FULL, cars=((11.0, 0.0, 0.0),)))),
              "route": ("the route", dataclasses.replace(scene, route="right")),
              "motion": ("the motion of the ego", dataclasses.replace(scene, motion=World(11.0, 2.0)))}
    if ask.scatter > SAME_M:
        return finding("sheet", NOT_MEASURED, "its plans for the same question differ anyway")
    base = ask.plan(scene)
    changed = {key: (what, apart(base, ask.plan(other))) for key, (what, other) in others.items() if not needs[key]}
    uses = [f"{what} (`{key}`: {_metres(by)})" for key, (what, by) in changed.items() if by > max(SAME_M / 10, 2 * ask.scatter)]
    if uses:
        return finding("sheet", FAILED, f"it uses {' and '.join(uses)}, which its sheet does not name")
    return finding("sheet", PASSED, "it uses nothing that its sheet does not name")


def _start(plan: np.ndarray, step_s: float) -> float:
    """The speed at which a plan starts, from how far it gets in its first second."""
    n = max(2, round(1.0 / step_s))
    way = np.cumsum(np.hypot(*np.diff(np.vstack([(0.0, 0.0), plan[:n]]), axis=0).T))
    t = step_s * np.arange(1, len(way) + 1)
    return float(np.linalg.lstsq(np.stack([t, t ** 2 / 2], 1), way, rcond=None)[0][0])


def _speed(ask: Asker) -> dict:
    if ask.asked["horizon_s"] / ask.asked["step_s"] < 2:
        return finding("speed", NOT_MEASURED, "a plan of one point does not say how it starts")
    plans = [ask.plan(given(world)) for world in SPEEDS]
    if any(p is None for p in plans):
        return finding("speed", FAILED, f"no usable plan at some speeds: {ask.why}")
    starts = np.array([_start(p, ask.asked["step_s"]) for p in plans])
    now, begin = (np.array([world.ego(s)[1] for world in SPEEDS]) for s in (0.0, -HISTORY_S))

    def fits(speed) -> np.ndarray:
        return np.abs(starts - speed) < 0.5 + 0.1 * now

    evidence = {PROMISED: fits(now), "it were the one of two seconds before": fits(begin), "it were the one of a second before, or the mean of two": fits((now + begin) / 2),
                "it were taken for km/h": fits(now / 3.6), "it were given in km/h": fits(now * 3.6)}
    if not ask.learned:                     # a network that is lost in drawings may plan the same all the time
        evidence["it did not reach it"] = fits(np.median(starts))
    return settle("speed", "the plan goes on with the speed at the decision", "scenes", {"": evidence}, sure=not ask.learned)


def _command(ask: Asker) -> dict:
    scene = World(5.0, crossing=True)
    plans = {turn: ask.plan(given(scene, route=turn)) for turn in ("left", "straight", "right")}
    if any(p is None for p in plans.values()):
        return finding("command", FAILED, f"no usable plan at a crossing: {ask.why}")
    length = float(np.hypot(*np.diff(np.vstack([(0.0, 0.0), plans["left"]]), axis=0).T).sum())
    if length < CROSSING_M + 4.0:
        return finding("command", NOT_MEASURED, f"its plans are {length:.0f} m long at 5 m/s and do not reach the crossing")
    left, straight, right = (float(plans[turn][-1, 1]) for turn in ("left", "straight", "right"))
    text = f"told to go left, straight on and right, it ends {left:+.1f}, {straight:+.1f} and {right:+.1f} m to the left"
    if left - right > 1.0 and left > straight > right:
        return finding("command", PASSED, text)
    if right - left > 1.0:
        return finding("command", FAILED, f"{text}: left and right are swapped", "left and right are swapped")
    return finding("command", NOT_MEASURED if ask.learned else FAILED, f"{text}: it does not turn as it is told")


def _tracks(ask: Asker) -> dict:
    """How much shorter a car makes the plan, by where it is."""
    def shorter(world: World, car, route: str = "road") -> Optional[float]:
        free, held = (ask.plan(given(dataclasses.replace(world, cars=cars), route=route)) for cars in ((), (car,)))
        if free is None or held is None:
            return None
        return float(np.subtract(*(np.hypot(*np.diff(np.vstack([(0.0, 0.0), p]), axis=0).T).sum() for p in (free, held))))

    ahead, aside, speed = CAR_AHEAD
    cases = {"ahead": shorter(ROAD, CAR_AHEAD), "behind": shorter(ROAD, (-ahead, aside, speed)),
             "to the left": shorter(ROAD, (1.0, 1.3 * LANE_M, speed)), "to the right": shorter(ROAD, (1.0, -1.3 * LANE_M, speed))}
    if ask.sheet["needs"]["route"]:
        # On the way round a bend, and where the same place would be if left were right.
        radius = 16.0
        bend = World(6.0, bend=1 / radius)
        x, y, _ = bend.place(ahead)
        mirrored = (radius * math.atan2(x, radius + y), radius - math.hypot(x, radius + y), 0.0)
        cases.update({"in the bend": shorter(bend, (ahead, 0.0, 2.0)), "across the bend": shorter(bend, mirrored)})
    if None in cases.values():
        return finding("tracks", FAILED, f"no usable plan with a car {next(k for k, v in cases.items() if v is None)}: {ask.why}")
    text = "a slower car " + ", ".join(f"{where} makes the plan {by:.1f} m shorter" if k == 0 else f"{where} {by:.1f} m"
                                       for k, (where, by) in enumerate(cases.items()))
    on_its_way = {k: v for k, v in cases.items() if k in ("ahead", "in the bend")}
    least = min(on_its_way.values())
    wrong = [where for where, by in cases.items() if where not in on_its_way and by > max(1.0, max(on_its_way.values()) / 2)]
    if least > 1.0 and not wrong:
        return finding("tracks", PASSED, text)
    if wrong:
        return finding("tracks", FAILED, f"{text}. It takes a car {' or '.join(wrong)} for one that is in its way")
    return finding("tracks", NOT_MEASURED if ask.learned else FAILED, f"{text}. It does not mind a car {min(on_its_way, key=on_its_way.get)}")


# ── examples of its authors ──────────────────────────────────────────────────────────────

class Stills:
    """Images and a cloud that are at hand, as a SensorReader: {camera: [(time in us, image), ...]}. In the place of an
    image or of the cloud there can be a function that loads it."""

    def __init__(self, images: Dict[str, List[tuple]], cloud=None):
        self.images, self.cloud = {name: sorted(taken, key=lambda one: one[0]) for name, taken in images.items()}, cloud

    def available(self) -> Sequence[str]:
        return list(self.images)

    def _find(self, camera: str, t_us: Sequence[int]) -> List[tuple]:
        found = [next((one for one in reversed(self.images[camera]) if one[0] <= t), None) for t in t_us]
        return [] if None in found else found

    def frame_times(self, camera: str, t_us: Sequence[int]) -> List[int]:
        return [t for t, _ in self._find(camera, t_us)]

    def frames(self, camera: str, t_us: Sequence[int]) -> List[np.ndarray]:
        return [_loaded(image) for _, image in self._find(camera, t_us)]

    def lidar(self, t_us: int) -> Optional[np.ndarray]:
        return _loaded(self.cloud)


def _loaded(value):
    return value() if callable(value) else value


def write_sample(folder: str, sheet: dict, observation: Observation, plan, made: str, within_m: float = SAME_M):
    """Keep an example: what the authors' own code was given, as an Observation, and what it planned. `made` says
    how: which code, which version, which of their examples. The plan of the check may be `within_m` from it."""
    os.makedirs(folder, exist_ok=True)
    o, images = observation, []
    for camera, c in sheet["needs"]["cameras"].items():
        times = o.sensors.frame_times(camera, [o.t0_us - round(k * c["every_s"] * 1e6) for k in reversed(range(c["images"]))])
        for t, image in zip(times, o.sensors.frames(camera, times)):
            images.append([camera, int(t), f"{camera}-{t}.npy"])
            np.save(os.path.join(folder, images[-1][2]), np.asarray(image))
    if sheet["needs"]["lidar"]:
        np.save(os.path.join(folder, "lidar.npy"), np.asarray(o.sensors.lidar(o.t0_us)))
    plain = {f.name: getattr(o, f.name) for f in dataclasses.fields(o) if f.name not in ("sensors", "ego_history", "agent_history", "cameras")}
    with open(os.path.join(folder, "sample.json"), "w", encoding="utf-8") as fh:
        json.dump({"made": made, "within_m": within_m, "plan": [[float(x), float(y)] for x, y in plan], "observation": {
            **plain, "ego_history": [dataclasses.asdict(e) for e in o.ego_history],
            "agent_history": {k: [dataclasses.asdict(b) for b in boxes] for k, boxes in o.agent_history.items()},
            "cameras": {k: dataclasses.asdict(c) for k, c in o.cameras.items()}}, "images": images}, fh, indent=1)


def read_sample(folder: str) -> Tuple[Observation, dict]:
    """The observation of a kept example, and the rest of its file."""
    with open(os.path.join(folder, "sample.json"), encoding="utf-8") as fh:
        kept = json.load(fh)
    o, images, cloud = kept["observation"], {}, os.path.join(folder, "lidar.npy")
    for camera, t, name in kept["images"]:
        images.setdefault(camera, []).append((t, partial(np.load, os.path.join(folder, name))))
    return Observation(**{
        **o, "ego_history": [EgoState(**e) for e in o["ego_history"]],
        "agent_history": {k: [AgentBox(**b) for b in boxes] for k, boxes in o["agent_history"].items()},
        "cameras": {k: Camera(**{**c, **{part: tuple(c[part]) for part in ("position", "rotation", "distortion")}}) for k, c in o["cameras"].items()},
        "sensors": Stills(images, partial(np.load, cloud) if os.path.exists(cloud) else None)}), kept


def _sample(ask: Asker, folder: str) -> dict:
    if not ask.learned:
        return finding("sample", NOT_APPLICABLE, "it is a rule of this repository")
    there = sorted(os.path.dirname(path) for path in glob.glob(os.path.join(glob.escape(folder), "**", "sample.json"), recursive=True))
    if not there:
        return finding("sample", NOT_MEASURED, f"there is no example in {folder} (README.md, \"Input check\", says how to make one)")
    worst = (-1.0, 0.0, "")
    for path in there:
        try:
            observation, kept = read_sample(path)
            expected = np.array(kept["plan"], float).reshape(-1, 2)
            if not len(expected):
                raise ValueError("there is no plan in it")
        except (OSError, ValueError, KeyError, TypeError) as error:
            return finding("sample", FAILED, f"the example in {path} cannot be read: {type(error).__name__}: {error}")
        plan = ask.ask(observation)
        if plan is None:
            return finding("sample", FAILED, f"no usable plan for the example of its authors in {path}: {ask.why}")
        n = min(len(plan), len(expected))
        distance = apart(plan[:n], expected[:n])
        worst = max(worst, (distance / kept["within_m"], distance, kept["made"]))
    return finding("sample", PASSED if worst[0] <= 1.0 else FAILED,
                   f"for {len(there)} example(s) of its authors it is at most {_metres(worst[1])} from the one of their code ({worst[2]})")


# ── all questions ────────────────────────────────────────────────────────────────────────

# Which questions have to be settled before another one means anything, by their first words.
_READ = ("seed", "axes", "input")
AFTER = {"axes": ("seed",), "input": ("seed", "axes"), "sheet": ("seed", "axes"), "speed": _READ, "command": _READ, "tracks": (*_READ, "command"),
         "sample": (*_READ, "speed", "command", "tracks")}


def check(policy, sheet: dict, asked: dict, *, cameras: Optional[Dict[str, Tuple[Camera, float]]] = None, car: str = CAR[2],
          sample: Optional[str] = None) -> dict:
    """{"findings": [...], "measured": {...}}. `policy` has plan(observation). `asked` is the length of its plans, `cameras` are as
    from cameras_of(), `car` is what the dataset calls a car and `sample` the folder of its authors' examples."""
    if sheet["needs"]["recording"]:
        return {"findings": [finding("plans", NOT_APPLICABLE, "it returns the recorded drive")], "measured": {}}
    ask = Asker(policy, sheet, asked, cameras or {}, car)
    found = _all(ask, sample or os.path.join(SAMPLES, sheet["name"]))
    if not ask.took:
        return {"findings": found, "measured": {}}
    memory = policy.about().get("memory") if hasattr(policy, "about") else provenance.memory()
    took = ask.took[1:] or ask.took         # the first one may include what is only done once
    return {"findings": in_order(found, AFTER, sheet["waived"]), "measured": {
        "plans": len(ask.took), "plan_s": round(statistics.median(took), 6), "longest_plan_s": round(max(took), 6), "memory": memory}}


def _all(ask: Asker, sample: str) -> List[dict]:
    problem = _plans(ask)
    if problem:
        return [problem]
    needs, found = ask.sheet["needs"], [finding("plans", PASSED, "it returns a plan with all its points"), _seed(ask), _axes(ask)]
    found += [*_inputs(ask), _sheet(ask)]
    for name, question, needed, without in (
            ("speed", _speed, needs["motion"], "by its sheet it does not know how fast the ego is"),
            ("command", _command, needs["route"], "by its sheet it takes no route"),
            ("tracks", _tracks, needs["tracks"], "by its sheet it takes no boxes of the others")):
        found.append(question(ask) if needed else finding(name, NOT_APPLICABLE, without))
    return [*found, _sample(ask, sample)]
