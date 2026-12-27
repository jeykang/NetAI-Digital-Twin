#!/usr/bin/env python3
"""Rotations and frames of reference. Quaternions are written x, y, z, w; angles are radians,
counterclockwise from +x."""
from __future__ import annotations

import math
from typing import Sequence, Tuple

import numpy as np


def rotation(x: float, y: float, z: float, w: float) -> np.ndarray:
    return np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
                     [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
                     [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]])


def turned(a: Sequence[float], b: Sequence[float]) -> Tuple[float, float, float, float]:
    """The rotation that does b first and then a."""
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by, aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw, aw * bw - ax * bx - ay * by - az * bz)


def back(q: Sequence[float]) -> Tuple[float, float, float, float]:
    return -q[0], -q[1], -q[2], q[3]


def heading(yaw: float) -> Tuple[float, float, float, float]:
    return 0.0, 0.0, math.sin(yaw / 2), math.cos(yaw / 2)


def yaw_of(q: Sequence[float]) -> float:
    x, y, z, w = q
    return math.atan2(2.0 * (w * z + x * y), 1.0 - 2.0 * (y * y + z * z))


class Frame:
    """The frame of a vehicle that is at `position` with `attitude`, both given in another frame."""

    def __init__(self, position: Sequence[float], attitude: Sequence[float]):
        length = math.sqrt(sum(v * v for v in attitude))
        if not (math.isfinite(length) and length > 1e-6 and all(map(math.isfinite, position))):
            raise ValueError(f"not a pose: position {tuple(position)}, rotation {tuple(attitude)}")
        self.position = np.array(position, float)
        self.attitude = tuple(v / length for v in attitude)
        self.matrix = rotation(*self.attitude)

    def out(self, points) -> np.ndarray:
        """Points in this frame, n x 3, in the other one."""
        return np.asarray(points, float).reshape(-1, 3) @ self.matrix.T + self.position

    def into(self, points) -> np.ndarray:
        return (np.asarray(points, float).reshape(-1, 3) - self.position) @ self.matrix
