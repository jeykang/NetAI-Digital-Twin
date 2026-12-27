"""A recording whose truth is known, for the tests of the input check: clips of synthetic.py on a road that climbs, with
parked cars and people on foot beside it, a lidar on the roof, and a camera whose images show the grain of the road.
And the mistakes that an adapter can make with it."""
import dataclasses
import math
from functools import lru_cache

CLIPS = ("lead-03", "standing-03", "crossing-04", "bend-03", "bend-05", "bend-06", "bend-09")
SLOPE = 0.06
CAMERA_HZ, SWEEPS_HZ = 10, 10
# What it records, in the words of a sheet (registry/dataset-form.yaml)
SHEET = {"name": "recording", "images": "photographs", "lidar": True, "tracks": True, "route": True, "road_edges": True,
         "cameras": {"camera_front": {"looks": "front", "view_deg": 90, "width": 480, "height": 270, "hz": CAMERA_HZ}}}


def cloud(boxes, beams=(720, 40)):
    """What a lidar at (1.2, 0, 1.9) measures: where its beams meet the road or a box, in the frame of the vehicle. The
    boxes are (x, y, yaw, length, width, height) in that frame."""
    import numpy as np

    eye = np.array([1.2, 0.0, 1.9])
    around, down = np.meshgrid(np.linspace(-np.pi, np.pi, beams[0], endpoint=False), np.radians(np.linspace(-25.0, 2.0, beams[1])))
    ray = np.stack([np.cos(down) * np.cos(around), np.cos(down) * np.sin(around), np.sin(down)], -1).reshape(-1, 3)
    far = np.where(ray[:, 2] < -1e-9, -eye[2] / np.minimum(ray[:, 2], -1e-9), np.inf)
    for x, y, yaw, length, width, height in boxes:
        c, s = math.cos(yaw), math.sin(yaw)
        turn = np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])
        start, way, half = (eye - (x, y, height / 2)) @ turn, ray @ turn, np.array([length, width, height]) / 2
        with np.errstate(divide="ignore", invalid="ignore"):
            a, b = (-half - start) / way, (half - start) / way
        enter, leave = np.minimum(a, b).max(1), np.maximum(a, b).min(1)
        far = np.where((enter < leave) & (enter > 0), np.minimum(far, enter), far)
    hit = far < 70.0
    return (eye + far[hit, None] * ray[hit]).astype(np.float32)


@lru_cache(maxsize=None)
def _grain():
    """The brightness of the road, a pixel for every 6 cm. It repeats after 61 m."""
    import cv2
    import numpy as np

    noise = np.random.default_rng(5).normal(size=(1024, 1024)).astype(np.float32)
    rough = sum(cv2.GaussianBlur(np.tile(noise, (3, 3)), (0, 0), s)[1024:2048, 1024:2048] * s for s in (1.5, 4.0, 12.0))
    return np.tile(rough / rough.std(), (2, 2))


class Recording:
    name = "recording"
    vulnerable = None

    def list_clips(self):
        return list(CLIPS)

    def clip_info(self, clip_id):
        from scenario import ClipInfo

        return ClipInfo(drive_id=clip_id)

    def load(self, clip_id):
        return dataclasses.replace(_drive(clip_id), sensor_factory=self.sensor_reader)

    def sensor_reader(self, clip_id, max_t_us):
        return Reader(_drive(clip_id), max_t_us)


@lru_cache(maxsize=None)
def _drive(clip_id):
    from frames import heading, turned
    from scenario import AgentBox, Camera
    from synthetic import CAR, FRONT, LANE_M, PERSON, SyntheticAdapter, _Script

    sc, road = SyntheticAdapter().load(clip_id), _Script(clip_id).road
    ego, first, up = [], sc.ego[0], (0.0, -math.sin(math.atan(SLOPE) / 2), 0.0, math.cos(math.atan(SLOPE) / 2))
    gone, last = 0.0, first
    for e in sc.ego:
        gone, last = gone + math.dist((e.x, e.y), (last.x, last.y)), e
        ego.append(dataclasses.replace(e, z=SLOPE * gone, **dict(zip(("qx", "qy", "qz", "qw"), turned(heading(e.yaw), up)))))
    agents = dict(sc.agents)
    for k in range(8):
        side = 1 if k % 3 else -1
        x, y, yaw = road.at(12.0 + 16.0 * k, side * (1.2 if side < 0 else 2.2) * LANE_M)
        agents[f"parked-{k}"] = [AgentBox(e.t_us, f"parked-{k}", x, y, yaw, *CAR) for e in ego]
    for k, pace in enumerate((1.2, -1.4)):
        at = [road.at(40.0 + 50 * k + pace * (e.t_us - first.t_us) / 1e6, -1.8 * LANE_M) for e in ego]
        agents[f"walker-{k}"] = [AgentBox(e.t_us, f"walker-{k}", x, y, yaw + (0 if pace > 0 else math.pi), *PERSON)
                                 for e, (x, y, yaw) in zip(ego, at)]
    # The camera looks a little down and to the left, and does not sit in the middle.
    seen, tilt = heading(math.radians(12.0)), (0.0, math.sin(math.radians(2.0)), 0.0, math.cos(math.radians(2.0)))
    camera = Camera("camera_front", 480, 270, 240.0, 240.0, 236.0, 131.0, (1.6, 0.35, 1.5), turned(turned(seen, tilt), FRONT.rotation))
    return dataclasses.replace(sc, dataset=Recording.name, ego=ego, agents=agents, cameras={camera.name: camera})


class Reader:
    late_us = 0                     # so much older are the images than their times say

    def __init__(self, sc, max_t_us):
        self.sc, self.max_t_us = sc, max_t_us

    def available(self):
        return list(self.sc.cameras)

    def _last(self, t_us, hz):
        import numpy as np

        if np.max(t_us) > self.max_t_us:
            raise ValueError("this is the future")
        return [int((t - self.sc.ego[0].t_us) * hz // 1_000_000) for t in np.atleast_1d(t_us)]

    def frame_times(self, camera, t_us):
        k = self._last(t_us, CAMERA_HZ)
        return [] if min(k) < 0 else [self.sc.ego[0].t_us + i * 1_000_000 // CAMERA_HZ for i in k]

    def frames(self, camera, t_us):
        return [photograph(self.sc.clip_id, max(t - self.late_us, self.sc.ego[0].t_us)) for t in self.frame_times(camera, t_us)]

    def lidar(self, t_us):
        k, = self._last(t_us, SWEEPS_HZ)
        return None if k < 0 else sweep(self.sc.clip_id, self.sc.ego[0].t_us + k * 1_000_000 // SWEEPS_HZ)


@lru_cache(maxsize=None)
def sweep(clip_id, t):
    sc = _drive(clip_id)
    e = sc.ego_at(t)
    c, s = math.cos(e.yaw), math.sin(e.yaw)
    boxes = [(c * (b.x - e.x) + s * (b.y - e.y), c * (b.y - e.y) - s * (b.x - e.x), b.yaw - e.yaw, b.length, b.width, 1.5)
             for track in sc.agents.values() for b in track if b.t_us == t and math.dist((b.x, b.y), (e.x, e.y)) < 40.0]
    return cloud(boxes)


@lru_cache(maxsize=None)
def photograph(clip_id, t):
    import cv2
    import numpy as np
    from frames import Frame, rotation

    sc = _drive(clip_id)
    camera, e = sc.cameras["camera_front"], sc.ego_at(t)
    u, v = np.meshgrid(np.arange(camera.width), np.arange(camera.height))
    ray = np.stack([(u - camera.cx) / camera.fx, (v - camera.cy) / camera.fy, np.ones_like(u, float)], -1) @ rotation(*camera.rotation).T
    with np.errstate(divide="ignore"):
        far = np.where(ray[..., 2] < -1e-6, -camera.position[2] / ray[..., 2], 0.0)
    road = (far > 0) & (far < 60)
    at = Frame((e.x, e.y, e.z), (e.qx, e.qy, e.qz, e.qw)).out(np.array(camera.position) + far[..., None] * ray)
    cell = (at[:, :2] / 0.06 % 1024).astype(np.float32).reshape(*road.shape, 2)
    grey = np.where(road, 110 + 25 * cv2.remap(_grain(), cell, None, cv2.INTER_LINEAR), 200)
    return np.repeat(np.clip(grey, 0, 255).astype(np.uint8)[..., None], 3, 2)


# ── mistakes ─────────────────────────────────────────────────────────────────────────────

def _turn(angle, x, y):
    c, s = math.cos(angle), math.sin(angle)
    return c * x - s * y, s * x + c * y


def _pose(change):
    """change(pose, sc) -> what is different about it."""
    return {"load": lambda sc: dataclasses.replace(sc, ego=[dataclasses.replace(e, **change(e, sc)) for e in sc.ego])}


def _at(sc, t_us):
    return sc.ego[min(max(round((t_us - sc.ego[0].t_us) / 100_000), 0), len(sc.ego) - 1)]


def _box(change):
    """change(box, x and y as seen from the vehicle at that time, pose of the vehicle then, sc) -> what is different."""
    def one(b, sc):
        e = _at(sc, b.t_us)
        return dataclasses.replace(b, **change(b, _turn(-e.yaw, b.x - e.x, b.y - e.y), e, sc))
    return {"load": lambda sc: dataclasses.replace(sc, agents={k: [one(b, sc) for b in track] for k, track in sc.agents.items()})}


def _placed(e, xy, yaw=None):
    x, y = _turn(e.yaw if yaw is None else yaw, *xy)
    return {"x": e.x + x, "y": e.y + y}


def _camera(change):
    return {"load": lambda sc: dataclasses.replace(sc, cameras={k: dataclasses.replace(c, **change(c)) for k, c in sc.cameras.items()})}


def _lens(factor, all_of_it=False):
    return _camera(lambda c: {"fx": factor * c.fx, "fy": factor * c.fy, **({"cx": factor * c.cx, "cy": factor * c.cy} if all_of_it else {})})


def _moved(x=0.0, y=0.0, z=0.0):
    return _camera(lambda c: {"position": (c.position[0] + x, c.position[1] + y, c.position[2] + z)})


def _looks(axis, degrees):
    """The camera turned about one of its own axes."""
    def change(c):
        from frames import turned

        half = math.radians(degrees) / 2
        return {"rotation": turned(c.rotation, (*(math.sin(half) if k == axis else 0.0 for k in range(3)), math.cos(half)))}
    return _camera(change)


def _inverse(c, moved=False):
    from frames import Frame, back

    at = Frame((0.0, 0.0, 0.0), c.rotation)
    return {"rotation": back(c.rotation), **({"position": tuple(-at.into([c.position])[0])} if moved else {})}


def _x_ahead(c):
    from frames import back, turned
    from synthetic import FRONT

    return {"rotation": turned(c.rotation, back(FRONT.rotation))}


def _mirrored(c):
    x, y, z, w = c.rotation             # the camera's x axis goes on pointing to the right
    return {"position": (c.position[0], -c.position[1], c.position[2]), "rotation": (y, x, w, z)}


def _points(change):
    return {"lidar": change}


def _tilted(p):
    c, s = math.cos(math.radians(3.0)), math.sin(math.radians(3.0))
    return p @ [[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]]


def _velocity_of(seconds):
    return _pose(lambda e, sc: {"vx": _at(sc, e.t_us + seconds * 1e6).vx, "vy": _at(sc, e.t_us + seconds * 1e6).vy})


def _with_itself(sc):
    from scenario import AgentBox

    own = [AgentBox(e.t_us, "self", *_placed(e, (sc.ego_center, 0.0)).values(), e.yaw, 4.8, 2.0, "automobile") for e in sc.ego]
    return dataclasses.replace(sc, agents={**sc.agents, "self": own})


# {name: (what is wrong, the first word of the question that has to notice it, a part of the text that names it)}
MISTAKES = {
    # The three of June, in the adapter that was used then
    "June: velocity turned as if it were in the vehicle's frame":
        (_pose(lambda e, sc: dict(zip(("vx", "vy"), _turn(e.yaw, e.vx, e.vy)))), "speed", "turned out of the world's frame"),
    "June: acceleration in the world's frame":
        (_pose(lambda e, sc: dict(zip(("ax", "ay"), _turn(e.yaw, e.ax, e.ay)))), "acceleration", "given in the world's frame"),
    "June: cloud in the sensor's frame": (_points(lambda p: p - [1.2, 0.0, 1.9]), "ground", "the sensor on the roof"),
    "velocity in the vehicle's frame":
        (_pose(lambda e, sc: dict(zip(("vx", "vy"), _turn(-e.yaw, e.vx, e.vy)))), "speed", "given in the vehicle's frame"),
    "velocity in km/h": (_pose(lambda e, sc: {"vx": 3.6 * e.vx, "vy": 3.6 * e.vy}), "speed", "in km/h"),
    "velocity with y to the right": (_pose(lambda e, sc: {"vy": -e.vy}), "speed", "y pointed to the right"),
    "velocity of half a second before": (_velocity_of(-0.5), "moment", "0.5 s late"),
    "velocity of three seconds later": (_velocity_of(3.0), "moment", "3 s early"),
    "no acceleration": (_pose(lambda e, sc: {"ax": 0.0, "ay": 0.0}), "acceleration", "zero throughout"),
    "acceleration with y to the right": (_pose(lambda e, sc: {"ay": -e.ay}), "acceleration", "y pointed to the right"),
    "acceleration in g": (_pose(lambda e, sc: {"ax": e.ax / 9.81, "ay": e.ay / 9.81}), "acceleration", "in g"),
    "heading counted clockwise": (_pose(lambda e, sc: {"yaw": -e.yaw}), "heading", "clockwise"),
    "heading of a compass": (_pose(lambda e, sc: {"yaw": math.pi / 2 - e.yaw}), "heading", "compass"),
    "heading in degrees": (_pose(lambda e, sc: {"yaw": math.degrees(e.yaw)}), "heading", "in degrees"),
    "quaternion with w first": (_pose(lambda e, sc: {"qx": e.qw, "qy": e.qx, "qz": e.qy, "qw": e.qz}), "attitude", "w came first"),
    "quaternion left out": (_pose(lambda e, sc: {"qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0}), "attitude", "defaults"),
    "nose down for up": (_pose(lambda e, sc: {"qx": -e.qx, "qy": -e.qy}), "slope", "nose down counted as up"),
    "no slope in the quaternion": (_pose(lambda e, sc: {"qx": 0.0, "qy": 0.0, "qz": math.sin(e.yaw / 2), "qw": math.cos(e.yaw / 2)}),
                                   "slope", "taken for level"),
    "clock in milliseconds": ({"load": lambda sc: dataclasses.replace(
        sc, ego=[dataclasses.replace(e, t_us=e.t_us // 1000) for e in sc.ego],
        agents={k: [dataclasses.replace(b, t_us=b.t_us // 1000) for b in track] for k, track in sc.agents.items()})}, "clock", "no microseconds"),
    "boxes with another clock": (_box(lambda b, xy, e, sc: {"t_us": b.t_us + 60_000_000}), "clock", "after the last one"),
    "pose taken for the middle of the vehicle": ({"load": lambda sc: dataclasses.replace(sc, ego_center=0.0)}, "origin", "ego_center"),
    "boxes left in the vehicle's frame": (_box(lambda b, xy, e, sc: dict(zip("xy", xy))), "standing", "left in the vehicle's frame"),
    "boxes with y to the right": (_box(lambda b, xy, e, sc: _placed(e, (xy[0], -xy[1]))), "standing", "y pointed to the right"),
    "boxes with x to the right": (_box(lambda b, xy, e, sc: _placed(e, (-xy[1], xy[0]))), "standing", "x pointed to the right"),
    "boxes turned the wrong way round": (_box(lambda b, xy, e, sc: _placed(e, xy, -e.yaw)), "standing", "wrong way round"),
    "boxes moved but not turned": (_box(lambda b, xy, e, sc: _placed(e, xy, 0.0)), "standing", "moved but not turned"),
    "boxes turned but not moved": (_box(lambda b, xy, e, sc: dict(zip("xy", _turn(e.yaw, *xy)))), "standing", "not moved"),
    "boxes placed with the first pose": (_box(lambda b, xy, e, sc: _placed(sc.ego[0], xy)), "standing", "first pose"),
    "boxes placed with the pose of half a second later": (_box(lambda b, xy, e, sc: _placed(_at(sc, b.t_us + 5e5), xy)), "standing", "0.5 s later"),
    "heading of the boxes as seen from the vehicle": (_box(lambda b, xy, e, sc: {"yaw": b.yaw - e.yaw}), "moving", "seen from the vehicle"),
    "heading of the boxes counted clockwise": (_box(lambda b, xy, e, sc: {"yaw": -b.yaw}), "moving", "clockwise"),
    "length and width exchanged": (_box(lambda b, xy, e, sc: {"length": b.width, "width": b.length}), "moving", "length and width"),
    "the ego among the others": ({"load": _with_itself}, "own", "the ego itself"),
    "people with a class of their own": (_box(lambda b, xy, e, sc: {"label": "Fussgaenger"} if b.label == "person" else {}), "classes", "Fussgaenger"),
    "cloud at the height of the axle": (_points(lambda p: p - [0.0, 0.0, 0.35]), "ground", "height of the axle"),
    "cloud with y to the right": (_points(lambda p: p * [1.0, -1.0, 1.0]), "lidar", "y pointed to the right"),
    "cloud with x to the right": (_points(lambda p: p[:, [1, 0, 2]] * [-1.0, 1.0, 1.0]), "lidar", "x pointed to the right"),
    "cloud tilted by three degrees": (_points(_tilted), "ground", "rises by"),
    "calibration from vehicle to camera": (_camera(_inverse), "calibration", "from the vehicle to the camera"),
    "pose of the vehicle seen from the camera": (_camera(lambda c: _inverse(c, True)), "calibration", "vehicle seen from the camera"),
    "camera with x ahead": (_camera(_x_ahead), "calibration", "x ahead"),
    "calibration for half the size": (_lens(0.5, True), "calibration", "half the size"),
    "focal length a quarter too long": (_lens(1.25), "calibration", "a fifth shorter"),
    "camera counted from the axle": (_moved(z=-0.35), "calibration", "further up"),
    "camera that looks 3 degrees too far up": (_looks(0, 3.0), "calibration", "further down"),
    "camera with y to the right": (_camera(_mirrored), "calibration", "y pointed to the right"),
    "images of half a second before": ({"late_us": 500_000}, "timing", "0.5 s older"),
    "a sheet for another size": ({"sheet": {"width": 960, "height": 540}}, "camera", "270 x 480"),
    "a sheet for another rate": ({"sheet": {"hz": 30}}, "camera", "every 0.1 s"),
    "a reader that shows the future": ({"future": True}, "future", "after the decision"),
    "route from the vehicle's start": ({"load": lambda sc: dataclasses.replace(
        sc, route=[_turn(-sc.ego[0].yaw, x - sc.ego[0].x, y - sc.ego[0].y) for x, y in sc.route])}, "route", "at the start of the clip"),
    "route from the end": ({"load": lambda sc: dataclasses.replace(sc, route=sc.route[::-1])}, "route", "the other way"),
    "the middle of the road as its edge": ({"load": lambda sc: dataclasses.replace(sc, road_edges=[*sc.road_edges, sc.route])}, "road", "edges"),
}


class Mistaken(Recording):
    """The recording, handed out with a mistake."""

    def __init__(self, mistake):
        self.mistake = mistake

    def load(self, clip_id):
        return self.mistake.get("load", lambda sc: sc)(super().load(clip_id))

    def sensor_reader(self, clip_id, max_t_us):
        reader = super().sensor_reader(clip_id, max_t_us)
        reader.late_us = self.mistake.get("late_us", 0)
        if self.mistake.get("future"):
            reader.max_t_us = math.inf
        if "lidar" in self.mistake:
            measured = reader.lidar
            reader.lidar = lambda t_us: self.mistake["lidar"](measured(t_us))
        return reader
