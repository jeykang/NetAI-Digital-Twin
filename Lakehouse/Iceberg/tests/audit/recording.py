"""A recording whose truth is known, for the tests of the input check: clips of synthetic.py on a road that climbs, with
parked cars and people on foot beside it, a lidar on the roof, and a camera whose images show the grain of the road.
And the mistakes that an adapter can make with it."""
import dataclasses
import math
from functools import lru_cache

CLIPS = ("lead-03", "standing-03", "crossing-04", "bend-03", "bend-05", "bend-06", "bend-09")
SLOPE = 0.06
CAMERA_HZ, SWEEPS_HZ = 10, 10
ROAD = ("route", "road edges")
# What it records, in the words of a sheet (registry/dataset-form.yaml)
SHEET = {"name": "recording", "images": "photographs", "lidar": True, "tracks": True, "route": True, "road_edges": True, "waived": {},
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
    cloud_late_us = 0               # and the clouds

    def __init__(self, sc, max_t_us):
        self.sc, self.max_t_us = sc, max_t_us

    def _recorded(self, t_us):
        return min(max(t_us, self.sc.ego[0].t_us), self.sc.ego[-1].t_us)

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
        return [photograph(self.sc.clip_id, self._recorded(t - self.late_us)) for t in self.frame_times(camera, t_us)]

    def lidar(self, t_us):
        k, = self._last(t_us, SWEEPS_HZ)
        return None if k < 0 else sweep(self.sc.clip_id, self._recorded(self.sc.ego[0].t_us + k * 1_000_000 // SWEEPS_HZ - self.cloud_late_us))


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


def _to_the_left(c, degrees=5.0):
    from frames import heading, turned

    return {"rotation": turned(heading(math.radians(degrees)), c.rotation)}


def _x_ahead(c):
    from frames import back, turned
    from synthetic import FRONT

    return {"rotation": turned(c.rotation, back(FRONT.rotation))}


def _mirrored(c):
    x, y, z, w = c.rotation             # the camera's x axis goes on pointing to the right
    return {"position": (c.position[0], -c.position[1], c.position[2]), "rotation": (y, x, w, z)}


def _points(change):
    return {"lidar": change}


def _tilted(p, degrees=3.0):
    c, s = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    return p @ [[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]]


def _velocity_of(seconds):
    return _pose(lambda e, sc: {"vx": _at(sc, e.t_us + seconds * 1e6).vx, "vy": _at(sc, e.t_us + seconds * 1e6).vy})


def _reader(**how):
    """What a reader does otherwise: {the name of what it has: its replacement, made from the reader as it should be}"""
    return {"reader": how}


def _times(change):
    """change(when an image was taken, the time that was asked for) -> when it says that it was taken"""
    return lambda reader: (lambda camera, t_us, real=reader.frame_times: [change(t, asked) for t, asked in zip(real(camera, t_us), t_us)])


def _images(change):
    return lambda reader: (lambda camera, t_us, real=reader.frames: change(real(camera, t_us), reader))


def _images_at(change):
    return lambda reader: (lambda camera, t_us, real=reader.frames: change(real(camera, t_us), reader, reader.frame_times(camera, t_us)))


def _key_frames(images, reader, asked):
    """What a video gives when it is wound to a time and not decoded up to there: one image for a whole second."""
    start = reader.sc.ego[0].t_us
    return [photograph(reader.sc.clip_id, start + (t - start) // 1_000_000 * 1_000_000) for t in asked]


def _swapped(rows):
    return [*rows[:20], rows[21], rows[20], *rows[22:]]


def _in_the_future(reader):
    import copy

    free = copy.copy(reader)
    free.max_t_us = math.inf
    return free.lidar


def _more(boxes):
    """More road users: boxes(pose of the ego, sc) -> [(x, y, yaw, length, width, class), ...], one of each at every pose"""
    def load(sc):
        from scenario import AgentBox

        tracks = zip(*([(e.t_us, *box) for box in boxes(e, sc)] for e in sc.ego))
        return dataclasses.replace(sc, agents={**sc.agents, **{
            f"more-{k}": [AgentBox(t_us, f"more-{k}", *box) for t_us, *box in track] for k, track in enumerate(tracks)}})
    return {"load": load}


def _with_itself(clips=CLIPS):
    return _more(lambda e, sc: [(*_placed(e, (sc.ego_center, 0.0)).values(), e.yaw, 4.8, 2.0, "automobile")] if sc.clip_id in clips else [])


@lru_cache(maxsize=None)
def _cones(clip_id):
    from synthetic import LANE_M, _Script

    road = _Script(clip_id).road
    return [(*road.at(10.0 + 3.0 * k, -1.4 * LANE_M), 0.4, 0.4, "cone") for k in range(40)]


@lru_cache(maxsize=None)
def _scooters(clip_id):
    from synthetic import LANE_M, _Script

    road, start = _Script(clip_id).road, _drive(clip_id).ego[0].t_us
    return lambda t_us: [(*road.at(20.0 + 8.0 * k + 5.0 * (t_us - start) / 1e6, -1.2 * LANE_M)[:2], 0.0, 1.2, 0.6, "rider") for k in range(20)]


def _waits(sc):
    """In all clips but the last one the ego stands still, among much that stands as well. Nobody drives into it."""
    if sc.clip_id == CLIPS[-1]:
        return sc
    first, still = sc.ego[0], {"vx": 0.0, "vy": 0.0, "ax": 0.0, "ay": 0.0}
    return _more(lambda e, sc: _cones(sc.clip_id))["load"](dataclasses.replace(
        sc, ego=[dataclasses.replace(first, t_us=e.t_us, **still) for e in sc.ego], agents={k: v for k, v in sc.agents.items() if k.startswith("parked")}))


def _thinned(sc):
    """Poses at other intervals than the usual tenth of a second, and one of more than a second."""
    import numpy as np

    keep = np.random.default_rng(3).random(len(sc.ego)) < 0.7
    keep[len(keep) // 2:len(keep) // 2 + 13] = False
    return dataclasses.replace(sc, ego=[e for e, stays in zip(sc.ego, keep) if stays])


def _to_the_west(sc):
    """The same clip driven to the west, where a heading jumps between pi and -pi, with a little noise in it."""
    from frames import heading, turned

    by = math.pi - sc.ego[len(sc.ego) // 2].yaw

    def yaw(one):
        return math.remainder(one.yaw + by + 0.01 * (one.t_us // 100_000 % 3 - 1), math.tau)

    def there(one):
        return dict(zip("xy", _turn(by, one.x, one.y)), yaw=yaw(one))

    ego = [dataclasses.replace(e, **there(e), **dict(zip(("vx", "vy"), _turn(by, e.vx, e.vy))),
                               **dict(zip(("qx", "qy", "qz", "qw"), turned(heading(by), (e.qx, e.qy, e.qz, e.qw))))) for e in sc.ego]
    return dataclasses.replace(sc, ego=ego, agents={k: [dataclasses.replace(b, **there(b)) for b in track] for k, track in sc.agents.items()},
                               route=[_turn(by, *p) for p in sc.route], road_edges=[[_turn(by, *p) for p in line] for line in sc.road_edges])


def _bushes(p):
    """Points everywhere beside the road users, as from leaves."""
    import numpy as np

    at = np.random.default_rng(len(p)).uniform((-30.0, -30.0, 0.4), (30.0, 30.0, 1.6), (20_000, 3))
    taken, cell = np.zeros((66, 66), bool), lambda xy: tuple((xy // 1.0).astype(int).T + 33)
    for x, y in p[(p[:, 2] > 0.4) & (p[:, 2] < 1.6) & (np.abs(p[:, :2]) < 30.0).all(1), :2]:
        i, j = int(x // 1.0) + 33, int(y // 1.0) + 33
        taken[i - 2:i + 3, j - 2:j + 3] = True
    return np.vstack([p, at[~taken[cell(at[:, :2])]]])


# {name: (what is wrong, the first word of the question that has to notice it, a part of the text that names it)}
MISTAKES = {
    # The three of June, in the adapter that was used then
    "June: velocity turned as if it were in the vehicle's frame":
        (_pose(lambda e, sc: dict(zip(("vx", "vy"), _turn(e.yaw, e.vx, e.vy)))), "speed", "by the ego's heading once too often"),
    "June: acceleration in the world's frame":
        (_pose(lambda e, sc: dict(zip(("ax", "ay"), _turn(e.yaw, e.ax, e.ay)))), "acceleration", "given in the world's frame"),
    "June: cloud in the sensor's frame": (_points(lambda p: p - [1.2, 0.0, 1.9]), "ground", "the sensor on the roof"),
    "velocity in the vehicle's frame":
        (_pose(lambda e, sc: dict(zip(("vx", "vy"), _turn(-e.yaw, e.vx, e.vy)))), "speed", "given in the vehicle's frame"),
    "velocity in km/h": (_pose(lambda e, sc: {"vx": 3.6 * e.vx, "vy": 3.6 * e.vy}), "speed", "in km/h"),
    "velocity with x and y exchanged": (_pose(lambda e, sc: {"vx": e.vy, "vy": e.vx}), "speed", "x and y were exchanged"),
    "velocity with y to the right": (_pose(lambda e, sc: {"vy": -e.vy}), "speed", "y pointed to the right"),
    "velocity of half a second before": (_velocity_of(-0.5), "moment", "0.5 s late"),
    "velocity of three seconds later": (_velocity_of(3.0), "moment", "3 s early"),
    "no acceleration": (_pose(lambda e, sc: {"ax": 0.0, "ay": 0.0}), "acceleration", "zero throughout"),
    "acceleration with y to the right": (_pose(lambda e, sc: {"ay": -e.ay}), "acceleration", "y pointed to the right"),
    "acceleration with the opposite sign": (_pose(lambda e, sc: {"ax": -e.ax, "ay": -e.ay}), "acceleration", "the opposite sign"),
    "acceleration in g": (_pose(lambda e, sc: {"ax": e.ax / 9.81, "ay": e.ay / 9.81}), "acceleration", "in g"),
    "heading counted clockwise": (_pose(lambda e, sc: {"yaw": -e.yaw}), "heading", "clockwise"),
    "heading counted from the y axis": (_pose(lambda e, sc: {"yaw": e.yaw - math.pi / 2}), "heading", "if it were counted from the y axis"),
    "heading that points backwards": (_pose(lambda e, sc: {"yaw": e.yaw + math.pi}), "heading", "it pointed backwards"),
    "heading of a compass": (_pose(lambda e, sc: {"yaw": math.pi / 2 - e.yaw}), "heading", "compass"),
    "heading in degrees": (_pose(lambda e, sc: {"yaw": math.degrees(e.yaw)}), "heading", "in degrees"),
    "quaternion with w first": (_pose(lambda e, sc: {"qx": e.qw, "qy": e.qx, "qz": e.qy, "qw": e.qz}), "attitude", "w came first"),
    "quaternion from the world to the vehicle":
        (_pose(lambda e, sc: {"qx": -e.qx, "qy": -e.qy, "qz": -e.qz}), "attitude", "from the world to the vehicle"),
    "quaternion left out": (_pose(lambda e, sc: {"qx": 0.0, "qy": 0.0, "qz": 0.0, "qw": 1.0}), "attitude", "defaults"),
    "nose down for up": (_pose(lambda e, sc: {"qx": -e.qx, "qy": -e.qy}), "slope", "nose down counted as up"),
    "no slope in the quaternion": (_pose(lambda e, sc: {"qx": 0.0, "qy": 0.0, "qz": math.sin(e.yaw / 2), "qw": math.cos(e.yaw / 2)}),
                                   "slope", "taken for level"),
    "clock in milliseconds": ({"load": lambda sc: dataclasses.replace(
        sc, ego=[dataclasses.replace(e, t_us=e.t_us // 1000) for e in sc.ego],
        agents={k: [dataclasses.replace(b, t_us=b.t_us // 1000) for b in track] for k, track in sc.agents.items()})}, "clock", "no microseconds"),
    "poses that are not in order": ({"load": lambda sc: dataclasses.replace(sc, ego=_swapped(sc.ego))}, "clock", "the poses are not in the order"),
    "boxes that are not in order": ({"load": lambda sc: dataclasses.replace(sc, agents={k: _swapped(v) for k, v in sc.agents.items()})},
                                    "clock", "are not in the order of their times"),
    "sensors with another clock": ({"load": lambda sc: dataclasses.replace(
        sc, sensor_span_fn=lambda: tuple(q.t_us + 3_600_000_000 for q in (sc.ego[0], sc.ego[-1])))}, "clock", "the sensors have other times"),
    "boxes with another clock": (_box(lambda b, xy, e, sc: {"t_us": b.t_us + 60_000_000}), "clock", "after the last one"),
    "pose taken for the middle of the vehicle": ({"load": lambda sc: dataclasses.replace(sc, ego_center=0.0)}, "origin", "ego_center"),
    "boxes left in the vehicle's frame, from before the first pose on": ({"load": lambda sc: dataclasses.replace(
        MISTAKES["boxes left in the vehicle's frame"][0]["load"](sc), ego=sc.ego[15:])}, "standing", "left in the vehicle's frame"),
    "boxes left in the vehicle's frame": (_box(lambda b, xy, e, sc: dict(zip("xy", xy))), "standing", "left in the vehicle's frame"),
    "boxes with y to the right": (_box(lambda b, xy, e, sc: _placed(e, (xy[0], -xy[1]))), "standing", "y pointed to the right"),
    "boxes with x to the right": (_box(lambda b, xy, e, sc: _placed(e, (-xy[1], xy[0]))), "standing", "x pointed to the right"),
    "boxes turned the wrong way round": (_box(lambda b, xy, e, sc: _placed(e, xy, -e.yaw)), "standing", "wrong way round"),
    "boxes moved but not turned": (_box(lambda b, xy, e, sc: _placed(e, xy, 0.0)), "standing", "moved but not turned"),
    "boxes turned but not moved": (_box(lambda b, xy, e, sc: dict(zip("xy", _turn(e.yaw, *xy)))), "standing", "not moved"),
    "boxes placed with the first pose": (_box(lambda b, xy, e, sc: _placed(sc.ego[0], xy)), "standing", "first pose"),
    "boxes placed with the pose of half a second later": (_box(lambda b, xy, e, sc: _placed(_at(sc, b.t_us + 5e5), xy)), "standing", "0.5 s later"),
    "boxes placed with the pose of half a second before": (_box(lambda b, xy, e, sc: _placed(_at(sc, b.t_us - 5e5), xy)), "standing", "0.5 s earlier"),
    "boxes that point backwards": (_box(lambda b, xy, e, sc: {"yaw": b.yaw + math.pi}), "moving", "pointed backwards"),
    "boxes with a heading from the y axis": (_box(lambda b, xy, e, sc: {"yaw": b.yaw - math.pi / 2}), "moving", "turned by a quarter"),
    "boxes with the heading of their side": (_box(lambda b, xy, e, sc: {"yaw": b.yaw + math.pi / 2}), "moving", "turned back by a quarter"),
    "heading of the boxes as seen from the vehicle": (_box(lambda b, xy, e, sc: {"yaw": b.yaw - e.yaw}), "moving", "seen from the vehicle"),
    "heading of the boxes counted clockwise": (_box(lambda b, xy, e, sc: {"yaw": -b.yaw}), "moving", "clockwise"),
    "length and width exchanged": (_box(lambda b, xy, e, sc: {"length": b.width, "width": b.length}), "moving", "length and width"),
    "the ego among the others": (_with_itself(), "own", "the ego itself"),
    "people with a class of their own": (_box(lambda b, xy, e, sc: {"label": "Fussgaenger"} if b.label == "person" else {}), "classes", "Fussgaenger"),
    "cloud at the height of the axle": (_points(lambda p: p - [0.0, 0.0, 0.35]), "ground", "height of the axle"),
    "cloud with y to the right": (_points(lambda p: p * [1.0, -1.0, 1.0]), "lidar", "y pointed to the right"),
    "cloud with x to the right": (_points(lambda p: p[:, [1, 0, 2]] * [-1.0, 1.0, 1.0]), "lidar", "x pointed to the right"),
    "cloud with x to the left": (_points(lambda p: p[:, [1, 0, 2]] * [1.0, -1.0, 1.0]), "lidar", "x pointed to the left"),
    "cloud that points backwards": (_points(lambda p: p * [-1.0, -1.0, 1.0]), "lidar", "it pointed backwards"),
    "cloud of 0.6 s before": ({"cloud_late_us": 600_000}, "lidar", "0.6 s older"),
    "cloud of half a second later": ({"cloud_late_us": -500_000}, "lidar", "0.5 s younger"),
    "cloud with y to the right, and bushes": (_points(lambda p: _bushes(p) * [1.0, -1.0, 1.0]), "lidar", "y pointed to the right"),
    "cloud tilted by three degrees": (_points(_tilted), "ground", "rises by 3.0 degrees to the front"),
    "cloud that leans to one side": (_points(lambda p: _tilted(p[:, [1, 0, 2]], -4.0)[:, [1, 0, 2]]), "ground", "rises by 4.0 degrees to the right"),
    "calibration from vehicle to camera": (_camera(_inverse), "calibration", "from the vehicle to the camera"),
    "calibration with w first": (_camera(lambda c: {"rotation": (c.rotation[3], *c.rotation[:3])}), "calibration", "w first"),
    "pose of the vehicle seen from the camera": (_camera(lambda c: _inverse(c, True)), "calibration", "vehicle seen from the camera"),
    "camera with x ahead": (_camera(_x_ahead), "calibration", "x ahead"),
    "calibration for half the size": (_lens(0.5, True), "calibration", "half the size"),
    "calibration for twice the size": (_lens(2.0, True), "calibration", "twice the size"),
    "focal length a fifth too short": (_lens(0.8), "calibration", "a quarter longer"),
    "focal length a quarter too long": (_lens(1.25), "calibration", "a fifth shorter"),
    "camera counted from the axle": (_moved(z=-0.35), "calibration", "further up"),
    "camera that sits 35 cm too high": (_moved(z=0.35), "calibration", "further down"),
    "camera that looks 3 degrees too far down": (_looks(0, -3.0), "calibration", "3 degrees further up"),
    "camera that looks 5 degrees too far to the left": (_camera(_to_the_left), "calibration", "5 degrees further right"),
    "calibration of the camera at the back": (_camera(lambda c: _to_the_left(c, 180.0)), "calibration", "the vehicle drove backwards"),
    "camera that looks 3 degrees too far up": (_looks(0, 3.0), "calibration", "further down"),
    "camera with y to the right": (_camera(_mirrored), "calibration", "y pointed to the right"),
    "only the key frames of a video": (_reader(frames=_images_at(_key_frames)), "calibration", "the images did not change"),
    "images of half a second before": ({"late_us": 500_000}, "timing", "0.5 s older"),
    "images of half a second later": ({"late_us": -500_000}, "timing", "0.5 s younger"),
    "the nearest image, not the last one": (_reader(frame_times=_times(lambda t, asked: t + 100_000 * (asked - t > 50_000))), "camera", "after the time"),
    "images from long ago": (_reader(frame_times=_times(lambda t, asked: t - 1_000_000)), "camera", "is 1 s old"),
    "the same image all the time": (_reader(frames=_images(lambda images, r: [photograph(r.sc.clip_id, r.sc.ego[0].t_us)] * len(images))),
                                    "camera", "shows the same image although"),
    "images with numbers from 0 to 1": (_reader(frames=_images(lambda images, r: [image / 255.0 for image in images])), "camera", "gives float64 images"),
    "a calibration for another sheet": (_camera(lambda c: {"width": 960, "height": 540}), "camera", "is for images of 960 x 540"),
    "a sheet for another size": ({"sheet": {"width": 960, "height": 540}}, "camera", "270 x 480"),
    "a sheet for another rate": ({"sheet": {"hz": 30}}, "camera", "every 0.1 s"),
    "a reader that shows the future": ({"future": True}, "future", "camera_front answers a request for 1 us after"),
    "a cloud from the future": (_reader(lidar=_in_the_future), "future", "lidar answers a request for 1 us after"),
    "route from the vehicle's start": ({"load": lambda sc: dataclasses.replace(
        sc, route=[_turn(-sc.ego[0].yaw, x - sc.ego[0].x, y - sc.ego[0].y) for x, y in sc.route])}, "route", "at the start of the clip"),
    "route with y to the right": ({"load": lambda sc: dataclasses.replace(sc, route=[(x, -y) for x, y in sc.route])}, "route", "y pointed to the right"),
    "route from the end": ({"load": lambda sc: dataclasses.replace(sc, route=sc.route[::-1])}, "route", "the other way"),
    "route of another road": ({"load": lambda sc: dataclasses.replace(sc, route=[(x + 30.0, y + 30.0) for x, y in sc.route])},
                              "route", "None of the usual mistakes"),
    "road edges from another place": ({"load": lambda sc: dataclasses.replace(
        sc, road_edges=[[(x + 1000.0, y) for x, y in line] for line in sc.road_edges])}, "road", "None of the usual mistakes"),
    "the middle of the road as its edge": ({"load": lambda sc: dataclasses.replace(sc, road_edges=[*sc.road_edges, sc.route])}, "road", "edges"),
}


# {what is unusual about it and right all the same: (how, the questions that have to be answered with yes)}
UNUSUAL = {
    "the ego waits in most clips": ({"load": _waits}, ("heading", "speed", "standing", "route")),
    "poses with gaps": ({"load": _thinned}, ("clock", "heading", "speed", "moment", "acceleration", "origin", "standing", "route")),
    "a drive to the west": ({"load": _to_the_west}, ("heading", "attitude", "speed", "acceleration", "origin", "standing", "moving", "lidar", *ROAD)),
    "labels from before the first pose": ({"load": lambda sc: dataclasses.replace(sc, ego=sc.ego[15:])}, ("clock", "standing", "moving")),
    "scooters without a heading": (_more(lambda e, sc: _scooters(sc.clip_id)(e.t_us)), ("standing", "moving")),
    "more cones than cars": (_more(lambda e, sc: _cones(sc.clip_id)), ("standing", "classes")),
    "somebody close behind the vehicle": (_more(lambda e, sc: [(*_placed(e, (-1.6, 0.0)).values(), e.yaw, 0.6, 0.6, "person")]), ("own box",)),
    "a label inside the ego in one clip": (_with_itself(CLIPS[-1:]), ("own box",)),
    "clouds of two sweeps before": ({"cloud_late_us": 200_000}, ("clouds", "ground", "lidar")),
    "bushes beside the road": (_points(_bushes), ("clouds", "ground", "lidar")),
}


class Mistaken(Recording):
    """The recording, handed out with a mistake."""

    def __init__(self, mistake):
        self.mistake = mistake

    def load(self, clip_id):
        return self.mistake.get("load", lambda sc: sc)(super().load(clip_id))

    def sensor_reader(self, clip_id, max_t_us):
        reader = super().sensor_reader(clip_id, max_t_us)
        reader.late_us, reader.cloud_late_us = (self.mistake.get(name, 0) for name in ("late_us", "cloud_late_us"))
        if self.mistake.get("future"):
            reader.max_t_us = math.inf
        for what, instead in self.mistake.get("reader", {}).items():
            setattr(reader, what, instead(reader))
        if "lidar" in self.mistake:
            measured = reader.lidar
            reader.lidar = lambda t_us: self.mistake["lidar"](measured(t_us))
        return reader
