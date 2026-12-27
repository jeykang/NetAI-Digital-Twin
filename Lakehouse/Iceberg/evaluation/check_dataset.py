#!/usr/bin/env python3
"""The input check of a dataset: does its adapter hand out what scenario.py promises?

A wrong frame, unit or clock shows in the data themselves, because an adapter says most things more than once. The
velocity is also the change of position. A parked car stays where it is while the ego drives past it, if its boxes are
in the world frame. The road lies where the wheels are, and so must the lidar's. Every question below sets two such
statements against each other, and asks the same for the mistakes that are easily made (findings.py).

  clock          one clock in microseconds for poses, boxes and sensors, in order
  heading        the vehicle points where it goes
  attitude       the quaternion has the same heading
  slope          and its nose goes up where the road does
  speed          the velocity is the change of position, in the world frame
  moment         it is the one of its own pose, not of a little before or after
  acceleration   it is the change of velocity, in the vehicle's frame
  origin         the vehicle's box lies around its pose: the rear axle does not slide sideways in a turn
  standing       what stands keeps its place while the ego drives past
  moving         vehicles go where their boxes point
  own box        nobody is inside the ego, not even the ego itself
  classes        whoever walks counts as a vulnerable road user
  future         a sensor reader refuses what comes after the decision
  cameras        size, rate and colours of the images as in the sheet
  calibration    the road moves through the images as the ego's motion and the camera's calibration say
  timing         and does so at the time that the images are said to be of
  boxes seen     drawn boxes fill the ones that are projected into the image. Of photographs it saves pictures with
                 the boxes in them, for a person to look at
  ground         the road lies at height zero in the lidar's cloud, and level
  lidar          the points of a vehicle lie in its box
  route          the recorded driver followed it, in its direction
  road edges     and did not cross them

It has been tried on recordings of two public datasets with other sensors and conventions, Argoverse 2 and KITTI. With
the right adapter nothing fails. Of 40 mistakes that were built into it one after the other, all were rejected on the
first and 38 on the second: there, a camera that sits 0.33 m too low and images that are half a second old are "not
measured" (README.md, "Input check").
"""
from __future__ import annotations

import collections
import hashlib
import math
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from drive import Drive, angle_between, length, turned
from findings import FAILED, FEW, NOT_APPLICABLE, NOT_MEASURED, PASSED, PROMISED, finding, in_order, settle
from frames import yaw_of
from scenario import VRU_CLASSES

CLIPS = 12                      # how many are looked at
MOMENTS = 3                     # in each of them, for the sensors
NEAR_M = 40.0                   # boxes further away are not placed well enough to say whether something stands
STILL_M = 0.4                   # how far the places of something that stands may scatter
OTHER_WAY = np.array([1.0, -1.0])       # y to the right


# ── the ego ──────────────────────────────────────────────────────────────────────────────

def _speed(d: Drive) -> dict:
    i, j = d.windows(0.5)
    dt = (d.s[j] - d.s[i])[:, None]
    went = (d.place[j] - d.place[i]) / dt
    moves = length(went) > 1.0

    def fits(v):
        said = d.summed(v)
        return (length((said[j] - said[i]) / dt - went) < 0.5 + 0.05 * length(went))[moves]

    return {PROMISED: fits(d.v),
            "it were given in the vehicle's frame": fits(turned(d.yaw, d.v)),
            "it had been turned out of the world's frame": fits(turned(-d.yaw, d.v)),
            "y pointed to the right": fits(d.v * OTHER_WAY),
            "x and y were exchanged": fits(d.v[:, ::-1]),
            "it were in km/h": fits(d.v / 3.6)}


def _moment(d: Drive) -> dict:
    """Where the velocity changes, the one of half a second later is another one."""
    i, j = d.windows(0.5)
    dt = (d.s[j] - d.s[i])[:, None]
    went, summed = (d.place[j] - d.place[i]) / dt, d.summed(d.v)

    def later(by: float) -> np.ndarray:
        ends = [np.stack([np.interp(d.s[k] + by, d.s, summed[:, axis], np.nan, np.nan) for axis in (0, 1)], -1) for k in (i, j)]
        return (ends[1] - ends[0]) / dt

    with np.errstate(invalid="ignore"):
        now = later(0.0)
        changes = (length(later(0.5) - now) > 1.0) & (length(later(-0.5) - now) > 1.0)
        fits = {by: (length(later(by) - went) < 0.5)[changes] for by in (0.0, 0.5, -0.5, 1.0, -1.0, 3.0, -3.0)}
    return {PROMISED: fits.pop(0.0), **{f"it came {abs(by):g} s {'late' if by > 0 else 'early'}": e for by, e in fits.items()}}


def _acceleration(d: Drive) -> dict:
    """Twice summed up it is a way again. That way needs no velocity, which may be wrong itself."""
    i, j = d.windows(1.0)
    i, j, k = i[:-1], j[:-1], j[1:]
    even = (i < j) & (j < k) & (np.abs(d.s[i] + d.s[k] - 2 * d.s[j]) < 0.02)
    i, j, k = i[even], j[even], k[even]
    dt = ((d.s[k] - d.s[i]) / 2)[:, None]

    def bend(way):
        return (way[k] - 2 * way[j] + way[i]) / dt ** 2

    went = bend(d.place)
    changes = length(went) > 0.5

    def fits(a):
        return (length(bend(d.summed(d.summed(a))) - went) < 0.3 + 0.2 * length(went))[changes]

    return {PROMISED: fits(turned(d.yaw, d.a)),
            "it were given in the world's frame": fits(d.a),
            "y pointed to the right": fits(turned(d.yaw, d.a * OTHER_WAY)),
            "it had the opposite sign": fits(-turned(d.yaw, d.a)),
            "it were in g": fits(9.81 * turned(d.yaw, d.a))}


def _heading(d: Drive) -> dict:
    i, j = d.windows(0.5)
    way, middle = d.place[j] - d.place[i], (d.yaw[i] + d.yaw[j]) / 2
    dt = d.s[j] - d.s[i]
    straight = (length(way) / dt > 2.0) & (np.abs(d.yaw[j] - d.yaw[i]) / dt < 0.1)
    course = np.arctan2(way[:, 1], way[:, 0])

    def fits(yaw):
        return (angle_between(yaw, course) < 5.0)[straight]

    return {PROMISED: fits(middle), "it were counted clockwise": fits(-middle),
            "it were counted clockwise from the y axis, as a compass does": fits(math.pi / 2 - middle),
            "it were counted from the y axis": fits(middle + math.pi / 2), "it pointed backwards": fits(middle + math.pi),
            "it were in degrees": fits(np.radians(middle))}


def _attitude(d: Drive) -> dict:
    at = np.searchsorted(d.s, np.arange(d.s[0], d.s[-1], 0.5))
    x, y, z, w = d.q[at].T
    return {PROMISED: angle_between([yaw_of(q) for q in zip(x, y, z, w)], d.yaw[at]) < 1.0,
            "w came first": angle_between([yaw_of(q) for q in zip(y, z, w, x)], d.yaw[at]) < 1.0,
            "it turned from the world to the vehicle": angle_between([yaw_of(q) for q in zip(-x, -y, -z, w)], d.yaw[at]) < 1.0}


def _slope(d: Drive) -> dict:
    i, j = d.windows(2.0)
    far = length(d.place[j] - d.place[i])
    x, y, z, w = d.q.T
    up = d.summed(2 * (x * z - w * y)[:, None])[:, 0]                   # how far the x axis points up, summed over time
    with np.errstate(divide="ignore", invalid="ignore"):
        slope = (d.z[j] - d.z[i]) / far
    steep = (far > 6.0) & (np.abs(slope) > 0.02)
    nose, slope = ((up[j] - up[i]) / (d.s[j] - d.s[i]))[steep], slope[steep]
    return {PROMISED: np.abs(nose - slope) < np.abs(slope) / 2, "nose down counted as up": np.abs(-nose - slope) < np.abs(slope) / 2,
            "the vehicle were taken for level at all times": np.abs(nose) < 1e-6}


def _origin(drives: Dict[str, Drive]) -> dict:
    """The rear axle of a car goes where the car points, also in a turn, and whatever lies ahead of it swings out by its
    distance times the turn rate. So turns say how far the pose lies ahead of the axle, and with that where the middle
    of the box is: half the wheelbase further on, which is about 0.29 of a car's length."""
    said = {}
    for clip, d in drives.items():
        i, j = d.windows(0.5)
        dt = d.s[j] - d.s[i]
        rate = (d.yaw[j] - d.yaw[i]) / dt
        way = turned(-(d.yaw[i] + d.yaw[j]) / 2, d.place[j] - d.place[i]) / dt[:, None]
        turns = (np.abs(rate) > 0.1) & (way[:, 0] > 1.0) & (way[:, 0] < 12.0)
        if turns.sum() >= FEW:
            ahead = float((way[turns, 1] * rate[turns]).sum() / (rate[turns] ** 2).sum())
            said[clip] = (ahead, d.sc.ego_center + ahead - 0.29 * d.sc.ego_length, d.sc)
    if not said:
        return finding("origin", NOT_MEASURED, f"no turn in {len(drives)} clips")
    ahead, off = (float(np.median([v[k] for v in said.values()])) for k in (0, 1))
    sc = next(iter(said.values()))[2]
    text = (f"in the turns of {len(said)} clips the pose is {abs(ahead):.1f} m {'ahead of' if ahead >= 0 else 'behind'} the rear "
            f"axle, and the adapter puts the middle of the box {sc.ego_center:.1f} m ahead of the pose")
    if abs(off) > 0.16 * sc.ego_length:
        return finding("origin", FAILED, f"{text}. It should be about {sc.ego_center - off:.1f} m (ego_center)")
    return finding("origin", PASSED, text)


# ── the others ───────────────────────────────────────────────────────────────────────────

def _standing(d: Drive) -> dict:
    """Which tracks stand still under each reading. Most never do: they move, or are out of sight too soon."""
    readings = {
        PROMISED: lambda s, xy: xy,
        "they were left in the vehicle's frame": d.placed,
        "they had been turned the wrong way round": lambda s, xy: d.placed(s, turned(d.pose(s)[1], xy - d.pose(s)[0])),
        "they had been turned but not moved to the vehicle's place": lambda s, xy: d.pose(s)[0] + xy,
        "they had been moved but not turned": lambda s, xy: d.placed(s, xy - d.pose(s)[0]),
        "y pointed to the right": lambda s, xy: d.placed(s, d.seen(s, xy) * OTHER_WAY),
        "x pointed to the right and y ahead": lambda s, xy: d.placed(s, d.seen(s, xy)[:, ::-1] * OTHER_WAY),
        "they had been placed with the first pose of the ego": lambda s, xy: d.placed(s, d.seen(0 * s, xy)),
        "they had been placed with the ego's pose of 0.5 s earlier": lambda s, xy: d.placed(s, d.seen(s - 0.5, xy)),
        "they had been placed with the ego's pose of 0.5 s later": lambda s, xy: d.placed(s, d.seen(s + 0.5, xy))}
    stands = {reading: [] for reading in readings}
    for s, xy, _, _ in d.tracks.values():
        inside = (s >= d.s[0]) & (s <= d.s[-1])
        s, xy = s[inside], xy[inside]
        if len(s) < FEW:
            continue
        for reading, move in readings.items():
            at = move(s, xy)
            near = length(at - d.pose(s)[0]) < NEAR_M
            still = False
            if near.sum() >= FEW and np.ptp(s[near]) >= 2.0:
                way = d.pose(s[near])[0]
                still = length(np.ptp(way, axis=0)) > 5.0 and math.sqrt(at[near].var(0).sum()) < STILL_M
            stands[reading].append(still)
    return {reading: np.array(e, bool) for reading, e in stands.items()}


def _moving(d: Drive) -> dict:
    out = []
    for s, xy, yaw, box in d.tracks.values():
        if max(box.length, box.width) < 3.0 or len(s) < 2:
            continue
        j = np.searchsorted(s, s + 1.0 - 1e-4)
        i = np.flatnonzero(j < len(s))
        j = j[i]
        way = xy[j] - xy[i]
        goes = (length(way) > 2.5) & (s[j] - s[i] < 1.5)
        if goes.any():
            course, box_yaw = np.arctan2(way[:, 1], way[:, 0])[goes], (yaw[i] + yaw[j])[goes] / 2
            ego = d.pose((s[i] + s[j])[goes] / 2)[1]
            fits = [np.median(angle_between(one, course)) < 10.0 for one in (
                box_yaw, box_yaw + ego, -box_yaw, box_yaw + math.pi, box_yaw + math.pi / 2, box_yaw - math.pi / 2)]
            long = box.length >= box.width
            out.append([fits[0] and long, fits[0] and not long, *fits[1:]])
    e = np.array(out, bool).reshape(-1, 7).T
    return dict(zip((PROMISED, "length and width were exchanged", "their heading were the one seen from the vehicle",
                     "their heading were counted clockwise", "their heading pointed backwards",
                     "their heading were turned by a quarter", "their heading were turned back by a quarter"), e))


def _own_box(drives: Dict[str, Drive]) -> dict:
    inside = {}
    for clip, d in drives.items():
        for track, (s, xy, _, box) in d.tracks.items():
            seen = d.seen(s, xy) - (d.sc.ego_center, 0.0)
            if ((np.abs(seen[:, 0]) < d.sc.ego_length / 2) & (np.abs(seen[:, 1]) < d.sc.ego_width / 2)).sum() >= 3:
                inside[clip] = f"{box.label} {track!r} of {clip}"
    seen = sum(bool(d.tracks) for d in drives.values())
    if not seen:
        return finding("own box", NOT_MEASURED, f"no road users in {len(drives)} clips")
    text = f"somebody's middle is inside the ego in {len(inside)} of {seen} clips"
    if len(inside) > max(1.0, seen / 10) or len(inside) == seen:
        return finding("own box", FAILED, f"{text}: {', '.join(list(inside.values())[:3])}. Is it the ego itself?")
    return finding("own box", PASSED, text + (f": {next(iter(inside.values()))}" if inside else ""))


def _classes(drives: Dict[str, Drive], vulnerable) -> dict:
    """Whoever is no longer and no wider than a person and moves at a walking pace is one."""
    known, unknown = 0, {}
    for d in drives.values():
        for s, xy, _, box in d.tracks.values():
            if max(box.length, box.width) < 1.3 and np.ptp(s) >= 2.0:
                pace = length(xy[-1] - xy[0]) / np.ptp(s)
                if 0.5 < pace < 3.5:
                    if box.label in VRU_CLASSES and box.label in vulnerable:
                        known += 1
                    else:
                        unknown[box.label] = unknown.get(box.label, 0) + 1
    n = known + sum(unknown.values())
    if n < FEW:
        return finding("classes", NOT_MEASURED, f"only {n} road users on foot in {len(drives)} clips")
    text = f"{known} of {n} road users on foot have a class that counts as vulnerable"
    if known < 0.8 * n:
        return finding("classes", FAILED, f"{text}, those called {', '.join(map(repr, unknown))} have not (scenario.VRU_CLASSES)")
    return finding("classes", PASSED, text)


# ── route and road ───────────────────────────────────────────────────────────────────────

def _to_line(points: np.ndarray, line: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """How far each point is from a line, and the direction of the line there."""
    a, along = line[:-1], np.diff(line, axis=0)
    size = np.maximum((along ** 2).sum(1), 1e-12)
    f = np.clip(((points[:, None] - a) * along).sum(2) / size, 0.0, 1.0)
    far = length(points[:, None] - (a + f[..., None] * along))
    k = far.argmin(1)
    return far[np.arange(len(points)), k], np.arctan2(along[k, 1], along[k, 0])


def _route(d: Drive) -> Optional[dict]:
    if not d.sc.route or len(d.sc.route) < 2:
        return None
    line = np.array(d.sc.route, float)[:, :2]
    at = np.searchsorted(d.s, np.arange(d.s[0], d.s[-1], 1.0))
    place, yaw = d.place[at], d.yaw[at]

    def fits(route):
        far, course = _to_line(place, route)
        return (far < 4.0) & (angle_between(course, yaw) < 60.0)

    first = d.pose(d.s[:1])
    return {PROMISED: fits(line), "it ran the other way": fits(line[::-1]),
            "it were in the frame of the vehicle at the start of the clip": fits(first[0] + turned(first[1], line)),
            "y pointed to the right": fits(line * OTHER_WAY)}


def _road_edges(d: Drive) -> Optional[dict]:
    """The middle of the vehicle keeps half its width from every edge, except for a few moments."""
    lines = [np.array(line, float)[:, :2] for line in d.sc.road_edges or () if len(line) > 1]
    if not lines:
        return None
    at = np.searchsorted(d.s, np.arange(d.s[0], d.s[-1], 0.5))
    middle = d.place[at] + turned(d.yaw[at], np.array([[d.sc.ego_center, 0.0]]))

    def fits(move):
        return np.min([_to_line(middle, move(line))[0] for line in lines], 0) > d.sc.ego_width / 2 - 0.2

    e = {PROMISED: fits(lambda line: line)}
    # An edge that is far from everything is one the vehicle never crosses, wherever it belongs.
    near = np.min([_to_line(middle, line)[0] for line in lines], 0) < 30.0
    return {PROMISED: e[PROMISED] & near}


# ── sensors ──────────────────────────────────────────────────────────────────────────────

def _problems(check: str, claim: str, found: Dict[str, Optional[str]], clips: int) -> dict:
    """The answer where every clip has either a problem or none. One bad clip among many is a remark."""
    wrong = {clip: text for clip, text in found.items() if text}
    if not found:
        return finding(check, NOT_MEASURED, f"nothing to look at in {clips} clips")
    if not wrong:
        return finding(check, PASSED, f"{claim} in {len(found)} clips")
    example = f"{next(iter(wrong))}: {next(iter(wrong.values()))}"
    if len(wrong) == len(found) or len(wrong) > max(1.0, len(found) / 10):
        return finding(check, FAILED, f"not in {len(wrong)} of {len(found)} clips. {example}")
    return finding(check, PASSED, f"{claim} in {len(found) - len(wrong)} of {len(found)} clips. Not in {example}")


def _clock(d: Drive) -> Optional[str]:
    steps = np.diff([q.t_us for q in d.sc.ego])
    if (steps < 0).any():
        return "the poses are not in the order of their times"
    if not 1_000 <= np.median(steps) <= 2_000_000:
        return f"the poses are {np.median(steps):g} apart, which are no microseconds"
    for track, boxes in d.sc.agents.items():
        if any(b.t_us < a.t_us for a, b in zip(boxes, boxes[1:])):
            return f"the boxes of {track!r} are not in the order of their times"
    if d.tracks:
        s = np.concatenate([t[0] for t in d.tracks.values()])
        outside = float(np.mean((s < d.s[0] - 0.5) | (s > d.s[-1] + 0.5)))
        if outside > 0.1:
            return f"{outside:.0%} of the boxes are from before the first pose or after the last one"
    span = d.sc.sensor_span_us()
    if span and not (span[0] < d.sc.ego[-1].t_us and span[1] > d.sc.ego[0].t_us):
        return "the sensors have other times than the poses"
    return None


def _future(adapter, clip: str, d: Drive, sheet: dict) -> Optional[str]:
    """Something the reader hands out from after the time it is bound to."""
    t = d.moments(MOMENTS)[MOMENTS // 2]
    reader = adapter.sensor_reader(clip, t)
    asks: Dict[str, Callable] = {name: lambda name=name: reader.frames(name, [t + 1]) for name in list(sheet["cameras"])[:1]}
    if sheet["lidar"]:
        asks["lidar"] = lambda: reader.lidar(t + 1)
    for what, ask in asks.items():
        try:
            got = ask()
        except Exception:
            continue
        if got is not None and len(got):
            return f"{what} answers a request for 1 us after the decision"
    return None


def _camera(adapter, clip: str, d: Drive, name: str, form: dict) -> Optional[str]:
    """What is not as the sheet says about a camera in a clip. LookupError when the clip has no images of it."""
    t = d.moments(MOMENTS)[MOMENTS // 2]
    reader, every = adapter.sensor_reader(clip, t), 1e6 / form["hz"]
    if reader is None or name not in reader.available():
        raise LookupError(name)
    back = [int(t - k * every / 3) for k in range(24)][::-1]
    times = list(reader.frame_times(name, back))
    if not times:
        raise LookupError(name)
    if any(a > b for a, b in zip(times, back)):
        return f"{name} gives images from after the time that was asked for"
    gap = np.median(np.diff(sorted(set(times)))) if len(set(times)) > 1 else math.inf
    if not 0.8 * every < gap < 1.25 * every:
        return f"{name} has an image every {gap / 1e6:.3g} s, the sheet says {every / 1e6:.3g} s"
    if t - times[-1] > 1.5 * every:
        return f"the last image of {name} is {(t - times[-1]) / 1e6:.2g} s old"
    first, last = reader.frames(name, [back[0], back[-1]])
    for image in (first, last):
        if np.asarray(image).dtype != np.uint8 or np.shape(image) != (form["height"], form["width"], 3):
            return (f"{name} gives {np.asarray(image).dtype} images of {' x '.join(map(str, np.shape(image)))}, the sheet says "
                    f"uint8 of {form['height']} x {form['width']} x 3")
    went = length(np.subtract(*d.pose((np.array([times[0], times[-1]]) - d.start) / 1e6)[0]))
    if went > 2.0 and np.array_equal(first, last):
        return f"{name} shows the same image although the ego has gone {went:.0f} m"
    calibration = d.sc.cameras.get(name)
    if calibration and (calibration.width, calibration.height) != (form["width"], form["height"]):
        return f"the calibration of {name} is for images of {calibration.width} x {calibration.height}"
    return None


# ── lidar ────────────────────────────────────────────────────────────────────────────────

def _road_height(cloud: np.ndarray) -> Tuple[Optional[float], float]:
    """Where the road lies in a cloud, and how far it tilts from end to end or side to side, in metres. The road is
    the layer with the most points near the vehicle."""
    heights = {}
    for end, x in (("ahead", 1), ("behind", -1)):
        for side, y in (("left", 1), ("right", -1)):
            z = cloud[(cloud[:, 0] * x > 4) & (cloud[:, 0] * x < 15) & (cloud[:, 1] * y > 0) & (cloud[:, 1] * y < 6)
                      & (np.abs(cloud[:, 2]) < 4), 2]
            if len(z) >= 50:
                n, bins = np.histogram(z, np.arange(-4.0, 4.01, 0.1))
                k = int((n[:-1] + n[1:]).argmax())
                heights[end, side] = float(np.median(z[(z >= bins[k]) & (z < bins[k + 2])]))
    if not heights:
        return None, 0.0
    tilt = max((abs(np.mean([h for k, h in heights.items() if k[n] == a]) - np.mean([h for k, h in heights.items() if k[n] == b]))
                for n, a, b in ((0, "ahead", "behind"), (1, "left", "right"))), default=0.0) if len(heights) == 4 else 0.0
    return float(np.median(list(heights.values()))), float(tilt)


def _ground(heights: List[Tuple[float, float]]) -> dict:
    if not heights:
        return finding("ground", NOT_MEASURED, "no lidar cloud with a road in it")
    height, tilt = (float(np.median([h[k] for h in heights])) for k in (0, 1))
    text = f"the road lies {abs(height):.2f} m {'below' if height < 0 else 'above'} zero in {len(heights)} clouds"
    if abs(height) > 0.2:
        why = (". Is the cloud still in the frame of the sensor on the roof?" if -3.0 < height < -1.0 else
               ". Is the pose at the height of the axle, or of another sensor?" if abs(height) < 1.0 else "")
        return finding("ground", FAILED, text + why)
    if tilt > 0.4:
        return finding("ground", FAILED, f"{text}, but it rises by {tilt:.1f} m from one end or side of the vehicle to the other")
    return finding("ground", PASSED, text)


def _in_boxes(d: Drive, t: int, cloud: np.ndarray, road: float) -> dict:
    """Which vehicles are full of points, and have none right beside them, under each reading. The height is measured
    by itself, so what counts here are the points between knee and roof above the road as it is."""
    points = cloud[(cloud[:, 2] - road > 0.4) & (cloud[:, 2] - road < 1.6), :2]
    now = (t - d.start) / 1e6

    def fills(points: np.ndarray, age: float) -> set:
        when, out = now - age, set()
        for track, (s, xy, yaw, box) in d.tracks.items():
            if not 3.0 < max(box.length, box.width) < 7.0 or np.abs(s - when).min() > 0.11:
                continue
            at = np.array([[np.interp(when, s, xy[:, 0]), np.interp(when, s, xy[:, 1])]])
            seen = d.seen(np.array([when]), at)[0]
            if not 4.0 < length(seen) < 30.0:
                continue
            rest = np.abs(turned(-(np.interp(when, s, yaw) - d.pose(when)[1]), points - seen))
            size = np.array([box.length, box.width]) / 2
            inside, around = ((rest < size + margin).all(1).sum() for margin in (0.15, 0.8))
            if inside >= 20 and inside >= 0.75 * around:
                out.add(track)
        return out

    # The last sweep that had ended may be up to two rounds of the sensor old, by the contract.
    e = {PROMISED: set().union(*(fills(points, age) for age in (0.0, 0.1, 0.2)))}
    for reading, cloud_, age in (("y pointed to the right", points * OTHER_WAY, 0.0), ("it pointed backwards", -points, 0.0),
                                 ("x pointed to the right and y ahead", points[:, ::-1] * OTHER_WAY, 0.0),
                                 ("x pointed to the left and y back", points[:, ::-1] * -OTHER_WAY, 0.0),
                                 ("it were 0.6 s older than its time says", points, 0.6), ("it were 0.5 s younger", points, -0.5),
                                 ("it were 1.5 s older than its time says", points, 1.5), ("it were 1.5 s younger", points, -1.5)):
        e[reading] = fills(cloud_, age)
    return {reading: np.array([track in full for track in d.tracks], bool) for reading, full in e.items()}


# ── all questions ────────────────────────────────────────────────────────────────────────

# Which questions have to be settled before another one means anything, by their first words.
AFTER = {"moment": ("speed",), "speed": ("moment",), "acceleration": ("heading",), "attitude": ("heading",), "slope": ("attitude", "heading"),
         "origin": ("heading",), "standing": ("heading",), "moving": ("standing", "heading"), "own": ("standing", "heading"),
         "classes": ("standing", "heading"), "calibration": ("timing", "slope", "attitude", "heading"),
         "timing": ("calibration", "slope", "attitude", "heading"), "boxes": ("standing", "slope", "attitude", "heading"),
         "lidar": ("standing", "moving", "ground", "heading"), "route": ("heading",)}
# check, claim, cases, function of a Drive, what else findings.settle has to know
OF_THE_EGO = (
    ("heading", "the ego goes where it points", "half seconds straight on", _heading, {}),
    ("attitude", "the quaternion has the heading of the pose", "poses", _attitude, {}),
    ("slope", "the nose goes up with the road", "stretches of two seconds on a slope", _slope, {"sure": False}),
    ("speed", "the velocity fits the way driven", "half seconds", _speed, {}),
    ("moment", "the velocity is that of its own pose", "half seconds in which it changes", _moment, {}),
    ("acceleration", "the acceleration bends the way as it was driven", "seconds in which the velocity changes", _acceleration, {}))
OF_THE_OTHERS = (
    ("standing", "what stands keeps its place while the ego drives past", "tracks", _standing, {"some": True}),
    ("moving", "vehicles go where their boxes point", "tracks", _moving, {}))


def chosen(adapter, n: int) -> List[str]:
    """`n` clips, always the same ones and from all over the dataset, whatever the order of their names means."""
    return sorted(adapter.list_clips(), key=lambda clip: hashlib.sha256(clip.encode()).hexdigest())[:n]


def _car(drives: Dict[str, Drive]) -> Optional[str]:
    """What the dataset calls a car: the usual class of whatever is as large as one."""
    called = collections.Counter(box.label for d in drives.values() for _, _, _, box in d.tracks.values()
                                 if 3.6 < box.length < 5.4 and 1.5 < box.width < 2.3)
    return called.most_common(1)[0][0] if called else None


def check(adapter, sheet: dict, clips: Optional[Sequence[str]] = None, n: int = CLIPS, folder: Optional[str] = None) -> dict:
    """{"clips": those that were looked at, "car": what they call a car, "findings": [...]}. `folder` gets the pictures."""
    named = list(clips) if clips else chosen(adapter, 3 * n)
    drives: Dict[str, Drive] = {}
    for clip in named:
        if len(drives) == (len(named) if clips else n):
            break
        sc = adapter.load(clip)
        if sc is not None and len(sc.ego) > 10 and not (sheet["tracks"] and sc.actors_missing):
            drives[clip] = Drive(sc)
    if not drives:
        return {"clips": [], "car": None, "findings": [finding("clips", FAILED, f"none of {len(named)} clips has " + (
            "ego motion and labels of the others" if sheet["tracks"] else "ego motion"))]}
    found = [_problems("clock", "poses, boxes and sensors have one clock", {c: _clock(d) for c, d in drives.items()}, len(drives))]
    if found[0]["answer"] == FAILED:            # nothing can be compared with anything then
        return {"clips": list(drives), "car": None, "findings": found}
    for name, claim, cases, ask, how in OF_THE_EGO:
        found.append(settle(name, claim, cases, {clip: ask(d) for clip, d in drives.items()}, **how))
        if name == "acceleration" and not any(d.a.any() for d in drives.values()):
            found[-1] = finding(name, FAILED, "it is zero throughout")
        if name == "attitude" and all((d.q == (0.0, 0.0, 0.0, 1.0)).all() for d in drives.values()):
            found[-1] = finding(name, FAILED, "qx, qy, qz and qw are left at their defaults")
    found.append(_origin(drives))
    if sheet["tracks"]:
        found += [settle(name, claim, cases, {clip: ask(d) for clip, d in drives.items()}, **how) for name, claim, cases, ask, how in OF_THE_OTHERS]
        found += [_own_box(drives), _classes(drives, getattr(adapter, "vulnerable", None) or VRU_CLASSES)]
    elif any(d.tracks for d in drives.values()):
        found.append(finding("tracks", FAILED, "the adapter gives some, although the sheet says that there are none"))
    else:
        found += [finding(name, NOT_APPLICABLE, "the dataset has no tracks") for name in ("standing", "moving", "own box", "classes")]
    found += _sensors(adapter, sheet, drives, folder)
    for key, name, claim, ask in (("route", "route", "the ego drives along its route", _route),
                                  ("road_edges", "road edges", "the ego stays within the road edges", _road_edges)):
        given = [d for d in drives.values() if getattr(d.sc, key)]
        if not sheet[key]:
            found.append(finding(name, NOT_APPLICABLE if not given else FAILED, "the dataset has none" if not given else
                                 "the adapter gives some, although the sheet says that there are none"))
        elif not given:
            found.append(finding(name, FAILED, f"the sheet says that there are some, and none of {len(drives)} clips has any"))
        else:
            found.append(settle(name, claim, "moments", {clip: ask(d) for clip, d in drives.items()}))
    return {"clips": list(drives), "car": _car(drives), "findings": in_order(found, AFTER)}


def _sensors(adapter, sheet: dict, drives: Dict[str, Drive], folder: Optional[str]) -> List[dict]:
    found, cameras = [], sheet["cameras"]
    timed = {clip: d for clip, d in drives.items() if d.moments(MOMENTS)}
    if not cameras and not sheet["lidar"]:
        return [finding(name, NOT_APPLICABLE, "the dataset has no sensors") for name in ("future", "cameras", "ground", "lidar")]
    readers = {clip: d for clip, d in timed.items() if adapter.sensor_reader(clip, d.moments(MOMENTS)[0]) is not None}
    if not readers:
        return [finding("sensors", FAILED, f"the sheet says that there are some, and none of {len(drives)} clips has a reader")]
    try:
        found.append(_problems("future", "nothing from after the decision is handed out",
                               {clip: _future(adapter, clip, d, sheet) for clip, d in readers.items()}, len(drives)))
        found += _cameras(adapter, sheet, readers, folder) if cameras else [finding("cameras", NOT_APPLICABLE, "the dataset has none")]
    except ImportError as error:
        found.append(finding("cameras", NOT_MEASURED, f"{error}: images need a Python with it"))
    return found + (_lidar(adapter, readers, sheet["tracks"]) if sheet["lidar"] else
                    [finding(name, NOT_APPLICABLE, "the dataset has no lidar") for name in ("ground", "lidar")])


def _cameras(adapter, sheet: dict, drives: Dict[str, Drive], folder: Optional[str]) -> List[dict]:
    import check_images                 # needs OpenCV

    found = []
    for name, form in sheet["cameras"].items():
        problems, there = {}, {}
        for clip, d in drives.items():
            try:
                problems[clip] = _camera(adapter, clip, d, name, form)
                there[clip] = d
            except LookupError:
                pass
        found.append(_problems(f"camera {name}", "images are as the sheet says", problems, len(drives)))
        if not there or found[-1]["answer"] == FAILED:
            continue
        calibrated = {clip: d for clip, d in there.items() if name in d.sc.cameras}
        if not calibrated:
            found.append(finding(f"calibration of {name}", NOT_MEASURED, "the adapter gives none"))
            continue
        clips = [(d, check_images.pairs_of(adapter, clip, d, name, form["hz"])) for clip, d in calibrated.items()]
        if sheet["images"] == "drawings" and sheet["tracks"]:
            found.append(check_images.drawn(name, clips))
            continue
        found += [check_images.calibration(name, clips), check_images.timing(name, clips)]
        picture = check_images.picture(name, clips, folder) if folder and sheet["tracks"] else None
        if picture:
            found.append(finding(f"boxes seen by {name}", NOT_MEASURED, f"for a person to look at: {picture}"))
    return found


def _lidar(adapter, drives: Dict[str, Drive], tracks: bool) -> List[dict]:
    heights, full = [], {}
    for clip, d in drives.items():
        parts = []
        for t in d.moments(MOMENTS):
            cloud = adapter.sensor_reader(clip, t).lidar(t)
            if cloud is None or not len(cloud):
                continue
            cloud = np.asarray(cloud, float)
            if cloud.ndim != 2 or cloud.shape[1] != 3 or not np.isfinite(cloud).all():
                return [finding("ground", FAILED, f"{clip}: a cloud of the shape {cloud.shape} with numbers that are none")]
            road, tilt = _road_height(cloud)
            if road is not None:
                heights.append((road, tilt))
                parts.append(_in_boxes(d, t, cloud, road))
        if parts:
            full[clip] = {reading: np.concatenate([p[reading] for p in parts]) for reading in parts[0]}
    return [_ground(heights), settle("lidar", "the points of a vehicle fill its box", "vehicles", full, some=True) if tracks else
            finding("lidar", NOT_APPLICABLE, "the dataset has no tracks that its points could be compared with")]
