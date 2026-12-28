#!/usr/bin/env python3
"""Dataset-agnostic scenario types and the adapter contract.

This is the seam that makes the evaluation pipeline multi-dataset. Everything
downstream (metrics, evaluators, policies) sees only these types; nothing downstream
imports a dataset module. Supporting a new dataset means writing one adapter that
produces `Scenario` objects — no changes to metrics or the evaluators.

Frame convention (the one thing an adapter must get right):
  All positions are in a single per-clip **world/odometry frame**, metres, with
  yaw in radians CCW from +x. Ego poses and agent boxes must be in the SAME frame.
  Datasets that store agents in a per-timestamp sensor/rig frame (NVIDIA PhysicalAI
  does) must lift them to world using the ego pose at that agent's reference
  timestamp — see `adapters.NvidiaAdapter`.

Time is integer microseconds on a single per-clip clock.
"""
from __future__ import annotations

import bisect
import hashlib
import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Protocol, Sequence, Tuple


@dataclass(frozen=True)
class EgoState:
    t_us: int
    x: float
    y: float
    yaw: float
    vx: float          # world-frame velocity
    vy: float
    # Full 3D pose. Planar metrics use x/y/yaw only, but real driving models want
    # the whole pose (Alpamayo consumes 3-D positions and 3x3 rotations), so an
    # adapter that has it should supply it. Defaults keep 2-D adapters valid.
    z: float = 0.0
    qx: float = 0.0
    qy: float = 0.0
    qz: float = 0.0
    qw: float = 1.0
    # Body-frame linear acceleration (x forward, y left). Some planners
    # (DiffusionDrive/Transfuser's 8-dim status vector) consume it directly, and
    # finite-differencing velocity is a poor substitute when the dataset records it.
    ax: float = 0.0
    ay: float = 0.0


@dataclass(frozen=True)
class AgentBox:
    t_us: int
    track_id: str
    x: float
    y: float
    yaw: float
    length: float
    width: float
    label: str

    @property
    def is_vru(self) -> bool:
        return self.label in VRU_CLASSES


VRU_CLASSES = {"person", "pedestrian", "rider", "cyclist", "bicycle",
               "motorcycle", "stroller", "animal"}


@dataclass(frozen=True)
class Camera:
    """One camera: its image, its lens and where it sits on the vehicle. cameras.py says where in the image a thing
    appears, and makes the images of one camera out of those of others."""
    name: str
    width: int
    height: int
    fx: float                   # focal lengths and principal point in pixels
    fy: float
    cx: float
    cy: float
    # Position in the frame of the ego pose (x forward, y left, z up), with the height counted from the
    # road, and the rotation from the camera's axes (x right, y down, z into the image) to that frame, as
    # a unit quaternion x, y, z, w.
    position: Tuple[float, float, float]
    rotation: Tuple[float, float, float, float]
    model: str = "pinhole"                  # or "fisheye", or "ftheta" (NVIDIA's cameras)
    distortion: Tuple[float, ...] = ()      # coefficients of `model`, in the order that protocol.py gives

    def __post_init__(self):
        for name in ("position", "rotation", "distortion"):         # also if an adapter gives lists: cameras are used as keys
            object.__setattr__(self, name, tuple(getattr(self, name)))


@dataclass(frozen=True)
class ClipInfo:
    """What a dataset says about a clip without opening it. None: it does not say."""
    drive_id: Optional[str] = None      # the drive it was cut from. Clips of one drive resemble
                                        # each other, so statistics have to count drives
    split: Optional[str] = None         # the publisher's part, such as "train" or "val"
    place: Optional[str] = None
    # ISO 8601, in the local time of the place: "2027-03-14" or "2027-03-14T18:20:00"
    recorded_at: Optional[str] = None
    # Its English name. With the time it says how high the sun stood (nvidia_ingestion/daylight.py)
    country: Optional[str] = None


class Times(Sequence):
    """The times of a list of states or boxes, so that bisect can search in it (before Python 3.10, it takes no key)."""
    __slots__ = ("_items",)

    def __init__(self, items):
        self._items = items

    def __len__(self):
        return len(self._items)

    def __getitem__(self, i):
        return self._items[i].t_us


def nearest(items: Sequence, t_us: int):
    """The one of `items` that is closest to `t_us`, or None if there are none. They are sorted by time. Of two that are
    as close the earlier one, and of several with the same time the first one."""
    if not items:
        return None
    times = Times(items)
    i = bisect.bisect_left(times, t_us)
    if i == len(items) or (i > 0 and t_us - times[i - 1] <= times[i] - t_us):
        i = bisect.bisect_left(times, times[i - 1])
    return items[i]


@dataclass
class Scenario:
    """One clip: ego trajectory, agent tracks, and the ego footprint."""
    clip_id: str
    dataset: str
    ego: List[EgoState]                       # sorted by t_us
    agents: Dict[str, List[AgentBox]]         # track_id -> sorted boxes
    ego_length: float = 4.87
    ego_width: float = 2.12
    meta: dict = field(default_factory=dict)
    # Adapter-supplied factory: (clip_id, max_t_us) -> SensorReader | None. Held as
    # a callable rather than an open handle so a Scenario stays picklable for the
    # multiprocessing pool; readers are built inside the worker, per decision point.
    sensor_factory: Optional[object] = None
    # Lazy () -> (t_min_us, t_max_us) for sensor coverage. Lazy because it costs an
    # extra file read and only sensor-consuming policies need it.
    sensor_span_fn: Optional[object] = None
    # How far the middle of the ego's box lies ahead of the ego pose, in metres. Poses are
    # often recorded at the rear axle, about 1.4 m behind the middle of a car. 0.0 is right
    # for a dataset whose poses are the middle of the vehicle.
    ego_center: float = 0.0
    # Why `agents` is empty although the road may not have been: the labels are missing or
    # cannot be read. None when the labels were read, whether or not they show anybody.
    actors_missing: Optional[str] = None
    # Where the ego was asked to drive, as (x, y) points in the world frame, from the start of
    # the clip on and preferably beyond its end. None when the dataset does not say.
    route: Optional[List[Tuple[float, float]]] = None
    # Lines the ego must not cross, in the world frame. None when they are not known: then
    # nobody can say whether a policy stayed on the road.
    road_edges: Optional[List[List[Tuple[float, float]]]] = None
    cameras: Dict[str, Camera] = field(default_factory=dict)

    def ego_at(self, t_us: int) -> Optional[EgoState]:
        return nearest(self.ego, t_us)

    def span_us(self) -> Tuple[int, int]:
        return (self.ego[0].t_us, self.ego[-1].t_us) if self.ego else (0, 0)

    def agent_span_us(self) -> Optional[Tuple[int, int]]:
        """Time range actually covered by agent annotations.

        NOT the same as the ego span: egomotion here runs to ~140 s while obstacle
        labels and video cover only the first ~20 s. Scoring outside this window
        silently evaluates against an empty scene, so every collision-based metric
        comes back perfect and the benchmark looks meaningless-but-fine.
        """
        ts = [b.t_us for tr in self.agents.values() for b in tr]
        return (min(ts), max(ts)) if ts else None

    def sensor_span_us(self) -> Optional[Tuple[int, int]]:
        if self.sensor_span_fn is None:
            return None
        try:
            return self.sensor_span_fn()
        except Exception:
            return None

    def future_egoframe(self, t0_us: int, n: int, dt_s: float) -> List[Tuple[float, float]]:
        """The recorded future as a policy would return it: ego frame at t0.

        Lives on Scenario (not the evaluator) so the oracle policy needs no closure
        over an adapter — which keeps policies picklable for multiprocessing.
        """
        e0 = self.ego_at(t0_us)
        if e0 is None:
            return [(0.0, 0.0)] * n
        c, s_ = math.cos(-e0.yaw), math.sin(-e0.yaw)
        out = []
        for k in range(n):
            e = self.ego_at(t0_us + int((k + 1) * dt_s * 1e6))
            if e is None:
                break
            dx, dy = e.x - e0.x, e.y - e0.y
            out.append((c * dx - s_ * dy, s_ * dx + c * dy))
        while len(out) < n:
            out.append(out[-1] if out else (0.0, 0.0))
        return out


@dataclass
class Observation:
    """What a policy is allowed to see. Nothing here may come from after `t0_us`.

    Keeping the future out of the observation is the whole point of the type: a
    policy that accidentally reads ground-truth future would score ~1.0 and look
    like a triumph. `evaluator` builds these by truncation, and `policies.ReplayHuman`
    is the *deliberate* oracle that bypasses it, as a calibration reference.
    """
    clip_id: str
    dataset: str
    t0_us: int
    ego_history: List[EgoState]               # up to and including t0
    # Up to and including t0. A track that has ended is still here: its last box says where somebody
    # was, so look at its t_us before you brake for it (policies.ReactiveIDM.MAX_BOX_AGE_US).
    agent_history: Dict[str, List[AgentBox]]
    ego_length: float
    ego_width: float
    horizon_s: float
    dt_s: float
    sensors: Optional["SensorReader"] = None   # None when the dataset has no sensors
    ego_center: float = 0.0                    # as in Scenario
    # The way ahead in the world frame, starting beside the vehicle (route_ahead). None when the
    # dataset has no route. With fewer than ROUTE_POINTS it ends there, and is empty beyond its end.
    route: Optional[List[Tuple[float, float]]] = None
    cameras: Dict[str, Camera] = field(default_factory=dict)   # as in Scenario
    # For a policy that samples (derive_seed): the same seed gives the same plan. Every decision
    # has one of its own. None leaves it to the policy.
    seed: Optional[int] = None

    @property
    def n_steps(self) -> int:
        return int(round(self.horizon_s / self.dt_s))

    @property
    def ego_state(self) -> EgoState:
        return self.ego_history[-1]

    @property
    def command(self) -> Optional[str]:
        """"left", "straight" or "right", for a policy that takes no route. None without one.

        The rule is the one AlpaSim's own drivers use for VaVAM and Alpamayo: how far to the
        side the route is at its first point COMMAND_AHEAD_M or more away."""
        if self.route is None:
            return None
        e = self.ego_state
        for x, y in self.route:
            dx, dy = x - e.x, y - e.y
            if math.hypot(dx, dy) >= COMMAND_AHEAD_M:
                aside = math.cos(e.yaw) * dy - math.sin(e.yaw) * dx
                return ("left" if aside > COMMAND_ASIDE_M else
                        "right" if aside < -COMMAND_ASIDE_M else "straight")
        return "straight"


HISTORY_S = 2.0                    # of ego motion in an Observation. NAVSIM conditions on 2 s
COMMAND_AHEAD_M = 20.0
COMMAND_ASIDE_M = 3.0
# What a policy gets to see of the route, the same as in AlpaSim: so many points over so many metres.
ROUTE_POINTS, ROUTE_LENGTH_M = 20, 80.0


def route_ahead(route: Sequence[Tuple[float, float]], x: float, y: float,
                n_points: int = ROUTE_POINTS) -> List[Tuple[float, float]]:
    """`n_points` places on a route from the one closest to (x, y) on, with the spacing that
    ROUTE_POINTS have over ROUTE_LENGTH_M. Fewer where the route ends before."""
    best = None
    for i, ((ax, ay), (bx, by)) in enumerate(zip(route, route[1:])):
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        f = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / length2)) if length2 else 0.0
        near = (ax + f * dx, ay + f * dy)
        distance = math.hypot(x - near[0], y - near[1])
        if best is None or distance < best[0]:
            best = (distance, i, near)
    if best is None:
        return list(route)
    points, (_, i, here) = [best[2]], best
    spacing = ROUTE_LENGTH_M / (ROUTE_POINTS - 1)
    wanted = spacing                    # how far along the rest of the route the next point lies
    for bx, by in route[i + 1:]:
        length = math.hypot(bx - here[0], by - here[1])
        while wanted <= length and len(points) < n_points:
            f = wanted / length
            points.append((here[0] + f * (bx - here[0]), here[1] + f * (by - here[1])))
            wanted += spacing
        wanted -= length
        here = (bx, by)
    return points


def derive_seed(*parts) -> int:
    """A seed that follows from what it is for, on every machine the same one: derive_seed(seed of
    the drive, time of the decision). It fits into 32 bits, because some libraries take no larger
    one, and is never 0, which AlpaSim takes for "any"."""
    digest = hashlib.sha256("|".join(map(str, parts)).encode()).digest()
    return int.from_bytes(digest[:4], "big") or 1


class SensorReader(Protocol):
    """History-bounded access to raw sensor data for a single decision point.

    Track-and-pose metrics need no sensors, but a real driving policy is a vision
    model, so the Observation has to be able to carry pixels — otherwise the
    "plug in your model" contract only admits planners that already have
    perception. A reader is constructed by the adapter and bound to `max_t_us`
    (= the decision time), and MUST refuse requests past it: that is what keeps
    the no-future guarantee true once sensors are in play.

    Optional: adapters without sensor data simply do not provide one, and
    `Observation.sensors` stays None.
    """

    def available(self) -> Sequence[str]:
        """Sensor names this reader can serve, e.g. camera ids."""
        ...

    def frames(self, camera: str, t_us: Sequence[int]):
        """Nearest frame at or before each timestamp, as HxWx3 uint8 RGB arrays."""
        ...

    def frame_times(self, camera: str, t_us: Sequence[int]) -> Sequence[int]:
        """When those frames were taken."""
        ...

    # Optional, for datasets with a lidar:
    #   lidar(t_us) -> (N, 3) points in the frame of the ego pose (x forward, y left, z up),
    #   from the last sweep that had ended by t_us


class DatasetAdapter(Protocol):
    """Implement this to plug a new dataset into the evaluation pipeline.

    Required source data is deliberately minimal — agent tracks and ego poses.
    Every AV dataset has both; no maps, no sensor data, no calibration beyond the
    ego footprint. That is what keeps Tier 1 dataset-agnostic (see FEASIBILITY.md).

    Whatever else the dataset has goes into the optional fields of Scenario and ClipInfo, and
    its sheet in registry/datasets/ says so: policies are matched against that (registry.py).
    What is missing stays None. An adapter does not make it up.

    What is computed about all clips of a dataset, Gold's signals for one (planning/signals.py), asks for no more
    than that. These help it, if there are any:

      root            the folder of the dataset, also the one for the files with its signals. An adapter that reads
                      files takes it as its argument `root`
      front_camera    the name of the camera that looks ahead, the widest one of several
      vulnerable      the classes of vulnerable road users among those of the dataset, if they are not VRU_CLASSES
      rare            the classes that are seldom seen (planning/behavioral_runner.py)
      blocked()       clips that must not be read although their files are there
      boxes(fields)   where many clips lie in one file: the boxes of one clip after the other, see planning/signals.py
      front_videos()  {clip id: path}, where the front camera has a video file for each clip
    """

    name: str

    def list_clips(self) -> Sequence[str]:
        """Clip ids this adapter can serve."""
        ...

    def load(self, clip_id: str) -> Optional[Scenario]:
        """Build a Scenario, or None if the clip lacks required data."""
        ...

    def clip_info(self, clip_id: str) -> ClipInfo:
        """The drive a clip belongs to, its part of the dataset, place and time: ClipInfo() if the
        dataset says none of it. It is asked about clips that are not in list_clips(), too, such as
        those that a policy was trained on, and does not fail there."""
        ...

    def sensor_reader(self, clip_id: str, max_t_us: int) -> Optional["SensorReader"]:
        """Optional. Return a reader bounded to `max_t_us`, or None if unsupported."""
        ...
