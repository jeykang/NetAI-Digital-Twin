#!/usr/bin/env python3
"""What another camera would show: the images of a dataset, re-projected to the cameras that a driving policy knows.

A policy reads directions and distances out of pixels. With another lens, or from another height, the same pixels stand
for others: the policy drives differently, and no error says why. OwnCameras gives it the views of the cameras it was
trained with, made from the images there are.

An image does not say how far away anything is. What is below the horizon is taken to lie on the road, and the rest to
be far away. That shows the road and its markings from where the policy's camera sits. What stands on the road is off
by a little, the more so the closer and the taller it is: from the height of the dataset's camera upwards it is still
seen from there. So upright things lean if one camera sits beside the other. If the image were only turned, everything
would be off by at least as much, the road included.

Nothing is made up. What no camera of the dataset sees stays black, and the share of the view that is covered goes into
the results. What it sees less sharply stays blurred. Colours, exposure and the bonnet are those of the dataset.

A camera is a scenario.Camera. registry/cameras/ has those of datasets and policies, and registry.py says which policy
needs a conversion on which dataset.
"""
from __future__ import annotations

import dataclasses
import math
from functools import lru_cache
from typing import Collection, Dict, List, Optional, Sequence, Tuple

import numpy as np

from frames import rotation
from policies import NoPlan, Policy
from scenario import Camera

LENSES = ("pinhole", "fisheye", "ftheta")       # protocol.py says what their coefficients mean
LEAST = 0.5                     # of a view has to be covered. A policy that sees more black than road is not tested by it
LITTLE = 0.005                  # for less of the view no further camera is used
AS_MUCH = 0.02                  # of cameras that cover the same but for this, the sharper one is taken
EVERY = 8                       # a view is measured at every eighth pixel of every eighth row


# ── lenses ───────────────────────────────────────────────────────────────────────────────

def _out(camera: Camera, angle: np.ndarray) -> np.ndarray:
    """How far from the middle of the image the lens shows what lies at this angle to its axis, in focal lengths."""
    if camera.model == "ftheta":
        return angle * (1 + sum(c * angle ** n for n, c in enumerate(camera.distortion, 1)))
    k = (*camera.distortion, *[0.0] * 6)
    if camera.model == "fisheye":
        a2 = angle ** 2
        return angle * (1 + a2 * (k[0] + a2 * (k[1] + a2 * (k[2] + a2 * k[3]))))
    r = np.tan(angle)
    r2 = r ** 2
    return r * (1 + r2 * (k[0] + r2 * (k[1] + r2 * k[2]))) / (1 + r2 * (k[3] + r2 * (k[4] + r2 * k[5])))


@lru_cache(maxsize=256)
def _table(camera: Camera) -> Tuple[np.ndarray, np.ndarray]:
    """Angles and what _out() makes of them, as far as the formula of the lens goes. Further out it turns back."""
    if camera.model not in LENSES:
        raise ValueError(f"{camera.name}: a lens of the model {camera.model!r} is not known here, only {', '.join(LENSES)}")
    most = math.radians(89.9 if camera.model == "pinhole" else 180.0)
    if camera.model == "fisheye" and len(camera.distortion) > 4 and camera.distortion[4] > 0:
        most = min(most, camera.distortion[4])
    angles = np.linspace(0.0, most, 8192)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        out = _out(camera, angles)
        rises = np.diff(out) > 0
    n = len(angles) if rises.all() else int(np.argmin(rises)) + 1
    return angles[:n], out[:n]


def _askew(camera: Camera, x: np.ndarray, y: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """What a pinhole lens that is not quite centred adds (tangential and thin prism), at tangents x and y."""
    p1, p2, s1, s2, s3, s4 = (*camera.distortion[6:], *[0.0] * 6)[:6]
    r2 = x * x + y * y
    return (2 * p1 * x * y + p2 * (r2 + 2 * x * x) + r2 * (s1 + s2 * r2),
            p1 * (r2 + 2 * y * y) + 2 * p2 * x * y + r2 * (s3 + s4 * r2))


def pixels(camera: Camera, seen: np.ndarray) -> np.ndarray:
    """Where in the image of `camera` things appear that lie in these directions from it, in its own axes (x right, y
    down, z into the image). Not a number where its lens shows nothing. The middle of the first pixel is (0, 0)."""
    x, y, z = np.moveaxis(np.asarray(seen, float), -1, 0)
    aside = np.hypot(x, y)
    angle = np.arctan2(aside, z)
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        far = np.where(aside > 0, _out(camera, angle) / aside, 0.0)
        u, v = far * x, far * y
        if camera.model == "pinhole" and any(camera.distortion[6:]):
            more = _askew(camera, x / z, y / z)
            u, v = u + more[0], v + more[1]
        at = np.stack([camera.fx * u + camera.cx, camera.fy * v + camera.cy], -1)
        at[~(angle < _table(camera)[0][-1])] = np.nan
    return at


def rays(camera: Camera, every: int = 1) -> np.ndarray:
    """The other way round: the directions in which the pixels look, as rows x columns x 3 unit vectors in the camera's
    axes, not a number where the lens shows nothing. With `every`, only for the middle one of so many rows and columns."""
    a, b = np.meshgrid((np.arange(every // 2, camera.width, every) - camera.cx) / camera.fx,
                       (np.arange(every // 2, camera.height, every) - camera.cy) / camera.fy)
    angles, out = _table(camera)

    def angle_at(x, y):
        far = np.hypot(x, y)
        return far, np.interp(far, out, angles, right=np.nan)

    x, y = a, b
    with np.errstate(divide="ignore", invalid="ignore"):
        # What a lens adds that is not centred is small, so taking it off again a few times is exact enough.
        for _ in range(5 if camera.model == "pinhole" and any(camera.distortion[6:]) else 0):
            far, angle = angle_at(x, y)
            f = np.where(far > 0, np.tan(angle) / far, 1.0)
            more = _askew(camera, f * x, f * y)
            x, y = a - more[0], b - more[1]
        far, angle = angle_at(x, y)
        f = np.where(far > 0, np.sin(angle) / far, 1.0)
    return np.stack([f * x, f * y, np.cos(angle)], -1)


def view_deg(camera: Camera) -> float:
    """The horizontal field of view, at the height of the optical axis."""
    row = rays(dataclasses.replace(camera, height=1, cy=0.0))[0]
    row = row[np.isfinite(row[:, 0])]
    return math.degrees(math.atan2(row[-1, 0], row[-1, 2]) - math.atan2(row[0, 0], row[0, 2]))


def looks_deg(camera: Camera) -> float:
    """Where it looks, in degrees to the left of straight ahead."""
    axis = rotation(*camera.rotation)[:, 2]
    return math.degrees(math.atan2(axis[1], axis[0]))


def ftheta(name: str, width: int, height: int, cx: float, cy: float, position: Sequence[float], rotation: Sequence[float], *,
           to_pixels: Sequence[float] = (), to_angle: Sequence[float] = ()) -> Camera:
    """A camera whose lens is given as a polynomial, with the constant first: NVIDIA's f-theta model. `to_pixels` leads from
    the angle to the axis, in radians, to the distance from the principal point, in pixels. `to_angle` leads back, and is
    used when there is no other. To that one, or if there is a constant, a polynomial of the fifth degree is fitted."""
    if len(to_pixels) and not to_pixels[0]:
        _, f, *bend = map(float, to_pixels)
    elif not len(to_pixels) and not len(to_angle):
        raise ValueError(f"{name}: no polynomial of its lens is given")
    else:
        corner = 1.05 * max(math.hypot(x - cx, y - cy) for x in (0, width - 1) for y in (0, height - 1))
        given = np.linspace(0.0, math.pi if len(to_pixels) else corner, 8192)
        made = np.polynomial.polynomial.polyval(given, to_pixels if len(to_pixels) else to_angle)
        back = np.flatnonzero(np.diff(made) <= 0)
        n = back[0] + 1 if len(back) else len(given)
        angle, far = (given[:n], made[:n]) if len(to_pixels) else (made[:n], given[:n])
        if far[-1] < corner:
            raise ValueError(f"{name}: the polynomial of its lens turns back within the image")
        angle, far = angle[far <= corner], far[far <= corner]
        f, *bend = map(float, np.linalg.lstsq(np.stack([angle ** n for n in range(1, 6)], 1), far, rcond=None)[0])
    return Camera(name, width, height, f, f, cx, cy, tuple(position), tuple(rotation), "ftheta", tuple(k / f for k in bend))


# ── one view out of others ───────────────────────────────────────────────────────────────

@lru_cache(maxsize=8)
def ways(camera: Camera, every: int = 1) -> np.ndarray:
    """rays() in the frame of the vehicle."""
    return (rays(camera, every) @ rotation(*camera.rotation).T).astype(np.float32)


def shown(camera: Camera, source: Camera, every: int = 1) -> np.ndarray:
    """Where in the image of `source` that is what the pixels of `camera` show. Not a number where it is not in it."""
    height = camera.position[2]
    if not height > 0:
        raise ValueError(f"{camera.name} sits {height:g} m above the road: positions are counted from there")
    looks = ways(camera, every)
    # One over how often the way fits in between camera and road, and 0 from the horizon upwards. That times the way from
    # one camera to the other is what the second one has to look further to the side.
    near = np.maximum(0.0, -looks[..., 2:]) / height
    at = pixels(source, (looks + near * np.subtract(camera.position, source.position)) @ rotation(*source.rotation))
    with np.errstate(invalid="ignore"):
        at[~((at >= 0) & (at <= (source.width - 1, source.height - 1))).all(-1)] = np.nan
    return at


def _finer(at: np.ndarray, every: int) -> float:
    """How many pixels of the source there are for one of the view, along a line. Below 1 the view is blurred."""
    across, down = (np.hypot(*np.moveaxis(np.diff(at, axis=axis), -1, 0)) / every for axis in (1, 0))
    both = np.sqrt(across[:-1] * down[:, :-1])
    return float(np.median(both[np.isfinite(both)])) if np.isfinite(both).any() else 0.0


@dataclasses.dataclass(frozen=True)
class Part:
    """What one camera contributes to a view."""
    source: str
    share: float                # of the view, where no part before it has something
    finer: float                # _finer()


def parts(camera: Camera, there: Sequence[Camera]) -> List[Part]:
    """Which of the cameras `there` make up the view of `camera`. The first one covers most of it, the others only fill
    what is missing: at a seam nothing fits quite, and cameras are not exposed alike."""
    left, found, out = True, [], []
    for source in there:
        at = shown(camera, source, EVERY)
        found.append((source.name, ~np.isnan(at[..., 0]), _finer(at, EVERY)))
    while found:
        most = max((seen & left).mean() for _, seen, _ in found)
        if most <= (LITTLE if out else 0.0):
            break
        name, seen, finer = max((f for f in found if (f[1] & left).mean() >= most - AS_MUCH), key=lambda f: f[2])
        out.append(Part(name, float((seen & left).mean()), finer))
        left = left & ~seen
        found = [f for f in found if f[0] != name]
    return out


class View:
    """The images of `camera`, put together from those of `sources`: from each what those before it do not show."""

    def __init__(self, camera: Camera, sources: Sequence[Camera]):
        self.camera, self.sources, self._ways = camera, tuple(sources), []
        left = np.ones((camera.height, camera.width), bool)
        for source in self.sources:
            at = shown(camera, source)
            mask = left & ~np.isnan(at[..., 0])
            left &= ~mask
            # Of an image that is much finer only every so many pixels would be looked at, so it is made smaller first.
            finer, size = _finer(at[::EVERY, ::EVERY], EVERY), (source.width, source.height)
            if finer > 1.3:
                size = max(1, round(source.width / finer)), max(1, round(source.height / finer))
            at = (at + 0.5) * np.divide(size, (source.width, source.height)) - 0.5
            at[~mask] = -1.0
            self._ways.append((at.astype(np.float32), mask.astype(np.uint8), size))
        self.covered = float(1.0 - left.mean())

    def __call__(self, images: Sequence[np.ndarray]) -> np.ndarray:
        """The view, from one image of each source."""
        import cv2

        view = np.zeros((self.camera.height, self.camera.width, 3), np.uint8)
        for source, image, (at, mask, size) in zip(self.sources, images, self._ways):
            image = np.asarray(image)
            if image.shape[:2] != (source.height, source.width):
                raise ValueError(f"an image of {source.name} is {image.shape[1]} x {image.shape[0]}, its calibration is for "
                                 f"{source.width} x {source.height}")
            if size != (source.width, source.height):
                image = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
            cv2.copyTo(cv2.remap(image, at, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE), mask, view)
        return view


@lru_cache(maxsize=8)
def view_of(camera: Camera, sources: Tuple[Camera, ...]) -> View:
    """What it takes to convert images is computed once for a clip."""
    return View(camera, sources)


# ── for a policy ─────────────────────────────────────────────────────────────────────────

class _Views:
    """The SensorReader of a dataset, with views in the place of its cameras."""

    def __init__(self, sensors, views: Dict[str, View]):
        self.sensors, self.views = sensors, views

    def available(self) -> Sequence[str]:
        return list(self.views)

    def _view(self, camera: str) -> View:
        if camera not in self.views:
            raise LookupError(f"{camera} is not among the cameras of the policy: {self.available()}")
        return self.views[camera]

    def frame_times(self, camera: str, t_us: Sequence[int]) -> Sequence[int]:
        """When the images were taken that most of the view is from. Those of the others are the last ones before `t_us`
        as well."""
        sources = self._view(camera).sources
        return self.sensors.frame_times(sources[0].name, t_us) if sources else list(t_us)

    def frames(self, camera: str, t_us: Sequence[int]) -> List[np.ndarray]:
        view = self._view(camera)
        if not view.sources:                        # nothing of it is seen, and the policy does not need it
            return [view(())] * len(t_us)
        taken = [self.sensors.frames(source.name, t_us) for source in view.sources]
        missing = [source.name for source, images in zip(view.sources, taken) if len(images) != len(t_us)]
        if missing and any(len(images) for images in taken):
            raise ValueError(f"{camera} is made from several cameras, and {', '.join(missing)} has no images at {list(t_us)}")
        return [] if missing else [view(images) for images in zip(*taken)]

    def lidar(self, *args, **kwargs):
        return self.sensors.lidar(*args, **kwargs)


class OwnCameras(Policy):
    """A policy that sees through its own cameras, whatever cameras the dataset has.

    `sources` names the cameras of the dataset that each of them is made from, the most important one first (parts). `idle`
    are those that its package asks for although it does not drive by them: nothing has to be covered of these."""
    needs_sensors = True

    def __init__(self, policy, cameras: Dict[str, Camera], sources: Dict[str, Sequence[str]], idle: Collection[str] = ()):
        self.policy, self.cameras, self.sources, self.idle = policy, dict(cameras), {k: tuple(v) for k, v in sources.items()}, frozenset(idle)
        self.name, self.needs_scenario = policy.name, getattr(policy, "needs_scenario", False)
        self.covered: Optional[float] = None        # share of the view in the last decision, of the camera with the least

    def __getattr__(self, name):                    # everything else that somebody wants to know about the policy
        if name.startswith("__") or name == "policy":           # asked for while it is being unpickled
            raise AttributeError(name)
        return getattr(self.policy, name)

    def plan(self, obs, *recording):
        self.covered = None
        if obs.sensors is None:                     # the policy knows what a decision without images means
            return self.policy.plan(obs, *recording)
        views = {}
        for name, camera in self.cameras.items():
            there = tuple(obs.cameras[source] for source in self.sources[name] if source in obs.cameras)
            if self.sources[name] and not there and name not in self.idle:
                raise NoPlan(f"{self.name} was trained with another camera than {self.sources[name][0]}, and without the calibration "
                             "of that one its images cannot be converted", "no_images")
            views[name] = view_of(camera, there)
        self.covered, least = min(((view.covered, name) for name, view in views.items() if name not in self.idle), default=(1.0, None))
        if self.covered < LEAST:
            raise NoPlan(f"the cameras of this clip cover {self.covered:.0%} of what {least} would show", "no_images")
        return self.policy.plan(dataclasses.replace(
            obs, cameras=dict(self.cameras), sensors=_Views(obs.sensors, views)), *recording)
