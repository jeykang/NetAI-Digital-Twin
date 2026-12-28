#!/usr/bin/env python3
"""The part of the input check that looks at images: do a camera's calibration, the motion of the ego, the clock and
the boxes belong together? (check_dataset.py has the other questions to a dataset.)

  calibration    pieces of the road are looked for in the image before, where the motion of the ego and the calibration
                 say that they were. They are only found if both are right, down to a focal length that is off by a
                 quarter or a camera that sits 35 cm higher. How far it is ahead or aside, the road does not show
  timing         the same where the ego begins to turn or to brake. At a steady speed the images could be older than
                 their times say, and nobody would notice
  drawn boxes    in a drawing (stand_in.py) every road user has the same colour, and it has to fill the projected boxes
  pictures       in a photograph only a person can say whether the boxes lie on the vehicles. It saves four images of
                 every camera with the boxes in them. No measurement here can take that over: on Argoverse 2 and KITTI
                 the contents of boxes that had been moved by a metre or by three seconds went on fitting as well
"""
from __future__ import annotations

import math
import os
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

import stand_in
from drive import Drive, length, turned
from findings import FAILED, FEW, FITS, NOT_MEASURED, PASSED, PROMISED, finding, settle
from frames import rotation
from scenario import VRU_CLASSES, Camera

FOUND = 0.2                     # share of the pieces of the road that have to be found again
PIECES = 40                     # fewer say nothing
SHIFTS = 0.004                  # so far, in widths of the image, a wrong clock has to move the road to be noticed
LENSES = ("pinhole", "fisheye")         # what `project` can do, with the coefficients in the order of protocol.py

# A camera for the projection: rotation from its axes to the vehicle's as a matrix, position, lens, and how many times
# larger the images are than the lens says.
View = Tuple[np.ndarray, np.ndarray, Camera, float]
FROM_BODY = np.array([[0.0, 0.0, 1.0], [-1.0, 0.0, 0.0], [0.0, -1.0, 0.0]])     # x right, y down, z ahead -> x ahead, y left, z up


def _view(camera: Camera) -> View:
    return rotation(*camera.rotation), np.array(camera.position, float), camera, 1.0


def _bent(camera: Camera, r: np.ndarray) -> np.ndarray:
    """How the lens changes a distance to the middle of the image. `r` is the tangent of the angle to the axis."""
    k = (*camera.distortion, *[0.0] * 6)
    if camera.model == "fisheye":
        angle = np.arctan(r)
        a2 = angle ** 2
        return angle * (1 + a2 * (k[0] + a2 * (k[1] + a2 * (k[2] + a2 * k[3]))))
    r2 = r ** 2
    return r * (1 + r2 * (k[0] + r2 * (k[1] + r2 * k[2]))) / (1 + r2 * (k[3] + r2 * (k[4] + r2 * k[5])))


def project(points: np.ndarray, view: View) -> np.ndarray:
    """Pixels of points in the vehicle's frame, not a number for those the camera does not see."""
    turn, place, camera, larger = view
    x, y, z = ((points - place) @ turn).T
    steep = np.linspace(0.0, 4.0, 200)
    rises = np.diff(_bent(camera, steep)) > 0            # further out the formula of the lens turns back
    reach = steep[len(steep) - 1 if rises.all() else int(np.argmin(rises))]
    with np.errstate(divide="ignore", invalid="ignore"):
        x, y = x / z, y / z
        r = np.hypot(x, y)
        f = np.where(r > 1e-9, _bent(camera, r) / r, 1.0)
        u, v = x * f, y * f
        if camera.model == "pinhole" and len(camera.distortion) > 6:
            p1, p2, s1, s2, s3, s4 = (*camera.distortion[6:], *[0.0] * 6)[:6]
            r2 = r ** 2
            u = u + 2 * p1 * x * y + p2 * (r2 + 2 * x * x) + r2 * (s1 + s2 * r2)
            v = v + p1 * (r2 + 2 * y * y) + 2 * p2 * x * y + r2 * (s3 + s4 * r2)
        pixels = np.stack([camera.fx * u + camera.cx, camera.fy * v + camera.cy], 1) * larger
        seen = (z > 0.3) & (r < reach) & (pixels > -0.5 * camera.width).all(1) & (pixels < 1.5 * camera.width).all(1)
    pixels[~seen] = np.nan
    return pixels


def _about(axis: int, degrees: float) -> np.ndarray:
    half = math.radians(degrees) / 2
    return rotation(*(math.sin(half) if k == axis else 0.0 for k in range(3)), math.cos(half))


def _mistaken(camera: Camera) -> Dict[str, View]:
    """The camera as it would be, had its calibration been read or written down in another way."""
    turn, place, _, _ = _view(camera)
    a, b, c, d = camera.rotation
    flip = np.diag([1.0, -1.0, 1.0])
    out = {"its rotation were the one from the vehicle to the camera": (turn.T, place, camera, 1.0),
           "its pose were the one of the vehicle seen from the camera": (turn.T, -turn.T @ place, camera, 1.0),
           "its rotation had w first": (rotation(b, c, d, a), place, camera, 1.0),
           "its axes were x ahead, y left and z up": (turn @ FROM_BODY, place, camera, 1.0),
           "y pointed to the right": (flip @ turn @ np.diag([-1.0, 1.0, 1.0]), flip @ place, camera, 1.0),
           "it were for images of twice the size": (turn, place, camera, 0.5),
           "it were for images of half the size": (turn, place, camera, 2.0)}
    for word, f in (("a fifth shorter", 0.8), ("a quarter longer", 1.25)):
        lens = Camera(camera.name, camera.width, camera.height, f * camera.fx, f * camera.fy, camera.cx, camera.cy,
                      camera.position, camera.rotation, camera.model, camera.distortion)
        out[f"its focal length were {word}"] = (turn, place, lens, 1.0)
    for word, sign in (("up", 1), ("down", -1)):
        out[f"it looked 3 degrees further {word}"] = (turn @ _about(0, 3.0 * sign), place, camera, 1.0)
        out[f"it sat 0.35 m further {word}"] = (turn, place + (0.0, 0.0, 0.35 * sign), camera, 1.0)
    for word, sign in (("left", 1), ("right", -1)):
        out[f"it looked 5 degrees further {word}"] = (_about(2, 5.0 * sign) @ turn, place, camera, 1.0)
    return out


def _rivals(camera: Camera) -> List[str]:
    """Those of the mistakes that would show. A camera that looks straight ahead is its own mirror image, for one."""
    turn, place, _, _ = _view(camera)
    return [reading for reading, (other, there, lens, larger) in _mistaken(camera).items()
            if np.trace(turn.T @ other) < 1 + 2 * math.cos(math.radians(2.5)) or abs(there[2] - place[2]) > 0.1
            or lens is not camera or larger != 1.0]


def _patches(view: View) -> np.ndarray:
    """Squares of two metres on the road where the camera looks, 16 x 16 points each, in the vehicle's frame."""
    turn, place, _, _ = view
    ahead = math.atan2(turn[1, 2], turn[0, 2])
    grid = (np.arange(16) + 0.5) / 8 - 1
    square = np.stack(np.meshgrid(grid, grid, indexing="ij"), -1).reshape(-1, 2)
    middles = [place[:2] + turned(ahead, np.array([far, aside])) for far in (4.0, 6.0, 8.0, 10.0, 12.0, 15.0, 18.0, 22.0)
               for aside in (-4.0, -2.0, 0.0, 2.0, 4.0)]
    return np.array([np.column_stack([square + middle, np.zeros(len(square))]) for middle in middles])


def _before(points: np.ndarray, d: Drive, s1: float, s2: float, late: float = 0.0) -> np.ndarray:
    """Where points in the frame of the vehicle at `s2` lay as seen from the vehicle at `s1`."""
    return d.frame(s1 + late).into(d.frame(s2 + late).out(points))


def _shift(d: Drive, view: View, s1: float, s2: float) -> float:
    """How far a clock that is off by half a second would move the road in the image before, in widths of the image."""
    points = _patches(view).reshape(-1, 3)[::19]
    now, *off = (project(_before(points, d, s1, s2, late), view) for late in (0.0, -0.5, 0.5))
    far = [length(pixels - now) for pixels in off]
    seen = np.isfinite(far).all(0)
    return min(float(np.median(f[seen])) for f in far) / view[2].width if seen.sum() >= 20 else 0.0


def pairs_of(adapter, clip: str, d: Drive, name: str, hz: float, n: int = 6, changing: int = 2) -> List[tuple]:
    """(time, image, time, image) between which the vehicle has gone about a metre, at `n` moments. A camera that takes
    only two images a second gives two that follow on each other, further apart. At `changing` of the moments the motion
    changes most, as `timing` needs it."""
    view, moments = _view(d.sc.cameras[name]), []
    for t in d.moments(40):
        s = (t - d.start) / 1e6
        speed = length(np.subtract(*d.pose(np.array([s, s - 0.5]))[0])) / 0.5
        if speed > 2.5:
            step = max(1 / hz, min(1.2 / speed, 0.25))
            moments.append((_shift(d, view, s - step, s), t, int(t - 1e6 * step)))
    most = sorted(moments, reverse=True)[:changing]
    rest = [m for m in moments if m not in most]
    chosen = most + [rest[int(k)] for k in np.linspace(0, len(rest) - 1, min(n - changing, len(rest)))]
    out = []
    for _, t, before in sorted(chosen, key=lambda m: m[1]):
        reader = adapter.sensor_reader(clip, t)
        times = [(x - d.start) / 1e6 for x in reader.frame_times(name, [before, t])]
        if len(times) == 2 and 0.4 < length(np.subtract(*d.pose(np.array(times))[0])) and times[1] - times[0] < max(0.4, 1.5 / hz):
            images = reader.frames(name, [before, t])
            out.append((times[0], np.asarray(images[0]), times[1], np.asarray(images[1])))
    return out


def _found_again(pairs: List[tuple], d: Drive, view: View, late: float = 0.0, moves: str = "on") -> List[Tuple[int, int]]:
    """For every pair of images (patches of the road that are where they should be in the first one, patches looked at)."""
    patches, out = _patches(view), []
    flat = patches.reshape(-1, 3)
    for s1, before, s2, after in pairs:
        there = flat if moves == "not" else _before(flat, d, *((s1, s2) if moves == "on" else (s2, s1)), late)
        at = [project(points, view).astype(np.float32).reshape(len(patches), -1, 2) for points in (there, flat)]
        size = np.array([after.shape[1], after.shape[0]])
        with np.errstate(invalid="ignore"):
            whole = np.all([((p > 1) & (p < size - 2)).all((1, 2)) for p in at], 0)
        # Too few pixels, or no structure in them, and any place looks like any other.
        wide = np.ptp(at[1], axis=1)
        whole &= (wide[:, 0] > 16) & (wide[:, 1] > 8)
        if not whole.any():
            out.append((0, 0))
            continue
        values = [cv2.remap(image, p[whole], None, cv2.INTER_LINEAR).astype(float) for image, p in zip((before, after), at)]
        parts = [v - v.mean(1, keepdims=True) for v in values]
        spread = [np.sqrt((v ** 2).mean(1)) for v in parts]
        clear = (spread[0] > 3.0) & (spread[1] > 3.0)
        out.append((int(((parts[0] * parts[1]).mean(1)[clear] > 0.9 * (spread[0] * spread[1])[clear]).sum()), int(clear.sum())))
    return out


def _grey(image: np.ndarray) -> np.ndarray:
    return cv2.GaussianBlur(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY), (0, 0), max(0.5, image.shape[1] / 1000))


def _look(name: str, clips: List[Tuple[Drive, List[tuple]]]) -> Callable[..., np.ndarray]:
    """look(view of a camera, ...) -> _found_again() for the images of all clips"""
    grey = [(d, [(s1, _grey(before), s2, _grey(after)) for s1, before, s2, after in pairs]) for d, pairs in clips]

    def look(view: Callable[[Camera], View] = _view, **how) -> np.ndarray:
        return np.array([one for d, pairs in grey for one in _found_again(pairs, d, view(d.sc.cameras[name]), **how)], float).reshape(-1, 2)
    return look


def _best(check: str, right: np.ndarray, others: Dict[str, np.ndarray], images: str = "images") -> dict:
    """The answer from what every reading finds again (_found_again). Images differ in how much of the road they show,
    so two readings are compared image by image."""
    def share(e: np.ndarray) -> float:
        return e[:, 0].sum() / max(e[:, 1].sum(), 1.0)

    def beats(a: np.ndarray, b: np.ndarray) -> bool:
        a, b = (e[:, 0] / np.maximum(e[:, 1], 5.0) for e in (a, b))
        return bool((a > b).sum() >= max(FEW, FITS * ((a > b).sum() + (a < b).sum())))

    ranked = sorted((r for r in others if others[r][:, 1].sum() >= PIECES), key=lambda r: -share(others[r]))
    n, fits = int(right[:, 1].sum()), share(right)
    text = f"{fits:.0%} of {n} pieces of the road in {len(right)} {images} are found again in the one before"
    for reading in ranked[:1]:
        if share(others[reading]) >= FOUND and beats(others[reading], right):
            return finding(check, FAILED, f"{text}. It would be {share(others[reading]):.0%} if {reading}", reading)
    if n < PIECES:
        return finding(check, NOT_MEASURED, f"only {n} pieces of the road in {len(right)} {images}: too little to tell")
    if fits < FOUND:
        return finding(check, NOT_MEASURED, f"only {text}: too little to tell")
    for reading in ranked:
        if not beats(right, others[reading]):
            return finding(check, NOT_MEASURED, f"{text}, but {share(others[reading]):.0%} as well if {reading}")
    return finding(check, PASSED, text + "".join(f", {share(others[reading]):.0%} if {reading}" for reading in ranked[:1]))


def calibration(name: str, clips: List[Tuple[Drive, List[tuple]]]) -> dict:
    """Pieces of the road are looked for in the image before, where the motion of the ego says they were. That only
    works if image, calibration, height of the road and motion belong together."""
    look = _look(name, clips)
    others = {reading: look(lambda camera, reading=reading: _mistaken(camera)[reading]) for reading in _rivals(clips[0][0].sc.cameras[name])}
    others.update({"the images did not change": look(moves="not"), "the vehicle drove backwards": look(moves="back")})
    return _best(f"calibration of {name}", look(), others)


def timing(name: str, clips: List[Tuple[Drive, List[tuple]]]) -> dict:
    """The same, only where an image from another moment would show the road elsewhere."""
    look = _look(name, [(d, [p for p in pairs if _shift(d, _view(d.sc.cameras[name]), p[0], p[2]) > SHIFTS]) for d, pairs in clips])
    return _best(f"timing of {name}", look(), {
        f"the images were {abs(late):g} s {'older' if late < 0 else 'younger'} than their times say": look(late=late)
        for late in (-0.5, 0.5, -1.0, 1.0, -3.0, 3.0)}, "images in which the motion changes")


def _corners(d: Drive, s: float, height: Callable[[str], float]) -> List[Tuple[str, np.ndarray]]:
    """The boxes at a time as eight corners in the vehicle's frame, standing on the road that the vehicle is on."""
    vehicle, out = d.frame(s), []
    for when, xy, yaw, box in d.tracks.values():
        k = int(np.abs(when - s).argmin())
        if abs(when[k] - s) > 0.11:
            continue
        at = np.array([np.interp(s, when, xy[:, 0]), np.interp(s, when, xy[:, 1])])
        flat = at + turned(np.interp(s, when, yaw), np.array(
            [(x * box.length / 2, y * box.width / 2) for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1))]))
        out.append((box.label, vehicle.into(np.array([(*p, vehicle.position[2] + z) for z in (0.0, height(box.label)) for p in flat]))))
    return out


def drawn(name: str, clips: List[Tuple[Drive, List[tuple]]]) -> dict:
    """In a drawing every road user has one colour (stand_in.py), and it has to be where the boxes are."""
    def boxes(d, s, view, shape) -> np.ndarray:
        image = np.zeros(shape[:2], np.uint8)
        for _, corners in _corners(d, s, lambda label: stand_in.HEIGHT_M.get(label, stand_in.CAR_HEIGHT_M)):
            depth = ((corners - view[1]) @ view[0])[:, 2]
            pixels = project(corners, view)
            if np.isfinite(pixels).all() and depth.min() < stand_in.FAR_M:
                cv2.fillConvexPoly(image, np.round(cv2.convexHull(pixels.astype(np.float32))).astype(np.int32), 1)
        return image > 0

    evidence: Dict[str, list] = {}
    for d, pairs in clips:
        camera = d.sc.cameras[name]
        views = {PROMISED: (_view(camera), 0.0), **{reading: (view, 0.0) for reading, view in _mistaken(camera).items()},
                 "the images were 0.5 s older than their times say": (_view(camera), -0.5),
                 "the images were 0.5 s younger than their times say": (_view(camera), 0.5)}
        for _, _, s, image in pairs:
            red = (np.abs(image.astype(int) - stand_in.ACTOR) < 12).all(2)
            blue = (np.abs(image[..., ::-1].astype(int) - stand_in.ACTOR) < 12).all(2)
            expected = boxes(d, s, _view(camera), image.shape)
            if max(red.sum(), blue.sum(), expected.sum()) < 150:
                continue

            def fits(a, b) -> bool:
                return bool((a & b).sum() > 0.9 * (a | b).sum())

            for reading, (view, late) in views.items():
                evidence.setdefault(reading, []).append(fits(boxes(d, s + late, view, image.shape), red))
            evidence.setdefault("the colours came as blue, green, red", []).append(fits(expected, blue))
    found = {reading: np.array(e, bool) for reading, e in evidence.items()}
    # A camera in the middle that looks straight ahead is its own mirror image, and so on: what cannot differ is no mistake.
    return settle(f"boxes seen by {name}", "drawn road users are where their boxes are", "images",
                  {name: {r: e for r, e in found.items() if r == PROMISED or not np.array_equal(e, found[PROMISED])}} if found else {})


def picture(name: str, clips: List[Tuple[Drive, List[tuple]]], folder: str) -> Optional[str]:
    """Saves four images of a camera with the boxes drawn into them, and says where."""
    tiles = []
    for d, pairs in clips:
        for _, _, s, image in pairs:
            view, shown, n = _view(d.sc.cameras[name]), image[:, :, ::-1].copy(), 0
            thick = max(1, image.shape[1] // 500)
            for label, corners in _corners(d, s, lambda label: 1.75 if label in VRU_CLASSES else 1.5):
                pixels = project(corners, view)
                if not np.isfinite(pixels).all() or np.linalg.norm(corners.mean(0)) > 50:
                    continue
                n += 1
                for a, b in [(k, (k + 1) % 4) for k in range(4)] + [(k + 4, (k + 1) % 4 + 4) for k in range(4)] + [(k, k + 4) for k in range(4)]:
                    cv2.line(shown, *(tuple(int(v) for v in pixels[p]) for p in (a, b)), (0, 200, 255), thick, cv2.LINE_AA)
            tiles.append((n, len(tiles), cv2.resize(shown, (960, round(960 * image.shape[0] / image.shape[1])))))
    best = [tile for _, _, tile in sorted(tiles, key=lambda tile: (-tile[0], tile[1]))[:4]]
    if not best:
        return None
    best += [np.zeros_like(best[0])] * (-len(best) % 2)
    path = os.path.join(folder, f"boxes-{name}.jpg")
    cv2.imwrite(path, np.vstack([np.hstack(best[k:k + 2]) for k in range(0, len(best), 2)]))
    return path
