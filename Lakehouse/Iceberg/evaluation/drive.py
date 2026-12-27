#!/usr/bin/env python3
"""A clip as arrays, for what looks at all of its poses at once (check_dataset.py, check_images.py)."""
from __future__ import annotations

from typing import List, Tuple

import numpy as np

from frames import Frame
from scenario import Scenario


class Drive:
    """The poses of a clip, by seconds since the first one, and the tracks of the others with the same clock."""

    def __init__(self, sc: Scenario):
        self.sc, self.start, e = sc, sc.ego[0].t_us, sc.ego
        self.s = np.array([(q.t_us - self.start) / 1e6 for q in e])
        self.place = np.array([(q.x, q.y) for q in e], float)
        self.yaw = np.unwrap([q.yaw for q in e])
        self.v = np.array([(q.vx, q.vy) for q in e], float)
        self.a = np.array([(q.ax, q.ay) for q in e], float)
        self.q = np.array([(q.qx, q.qy, q.qz, q.qw) for q in e], float)
        self.z = np.array([q.z for q in e], float)
        self.tracks = {track: (np.array([(b.t_us - self.start) / 1e6 for b in boxes]),
                               np.array([(b.x, b.y) for b in boxes], float),
                               np.unwrap([b.yaw for b in boxes]), boxes[0]) for track, boxes in sc.agents.items() if boxes}

    def windows(self, seconds: float) -> Tuple[np.ndarray, np.ndarray]:
        """Pairs of poses that lie so far apart, one pair after the other."""
        begin = np.arange(self.s[0], self.s[-1] - seconds + 1e-6, seconds)
        i, j = (np.searchsorted(self.s, t - 1e-4) for t in (begin, begin + seconds))
        whole = (j < len(self.s)) & (np.abs(self.s[np.minimum(j, len(self.s) - 1)] - self.s[i] - seconds) < seconds / 4)
        return i[whole], j[whole]

    def summed(self, values: np.ndarray) -> np.ndarray:
        """The integral of something over time, at every pose."""
        steps = np.diff(self.s)[:, None] * (values[1:] + values[:-1]) / 2
        return np.vstack([np.zeros((1, values.shape[1])), np.cumsum(steps, 0)])

    def moments(self, n: int) -> List[int]:
        """`n` times at which there are poses, boxes and sensors, in microseconds."""
        spans = [self.sc.span_us(), self.sc.agent_span_us(), self.sc.sensor_span_us()]
        begin, end = max(s[0] for s in spans if s), min(s[1] for s in spans if s)
        margin = min(1_000_000, (end - begin) // 4)
        return [int(t) for t in np.linspace(begin + margin, end - margin, n)] if end > begin else []

    def pose(self, s) -> Tuple[np.ndarray, np.ndarray]:
        """Place and heading at any time."""
        return np.stack([np.interp(s, self.s, self.place[:, k]) for k in (0, 1)], -1), np.interp(s, self.s, self.yaw)

    def frame(self, s: float) -> Frame:
        """The frame of the vehicle in space at any time, for what cameras see."""
        i = int(np.clip(np.searchsorted(self.s, s) - 1, 0, len(self.s) - 2))
        f = float(np.clip((s - self.s[i]) / (self.s[i + 1] - self.s[i]), 0.0, 1.0))
        a, b = self.q[i], self.q[i + 1] * (1.0 if self.q[i] @ self.q[i + 1] >= 0 else -1.0)
        return Frame((*self.pose(s)[0], np.interp(s, self.s, self.z)), (1 - f) * a + f * b)

    def seen(self, s: np.ndarray, xy: np.ndarray) -> np.ndarray:
        """Places in the world as seen from the vehicle at these times."""
        place, yaw = self.pose(s)
        return turned(-yaw, xy - place)

    def placed(self, s: np.ndarray, xy: np.ndarray) -> np.ndarray:
        """Places as seen from the vehicle, in the world."""
        place, yaw = self.pose(s)
        return place + turned(yaw, xy)


def turned(angle, xy: np.ndarray) -> np.ndarray:
    """Points in the plane, turned counterclockwise."""
    c, s = np.cos(angle), np.sin(angle)
    return np.stack([c * xy[..., 0] - s * xy[..., 1], s * xy[..., 0] + c * xy[..., 1]], -1)


def length(xy: np.ndarray) -> np.ndarray:
    """Of arrows in the plane."""
    return np.hypot(xy[..., 0], xy[..., 1])


def angle_between(a, b) -> np.ndarray:
    """The angle between two directions, in degrees."""
    return np.abs(np.degrees(np.angle(np.exp(1j * (np.asarray(a) - b)))))
