#!/usr/bin/env python3
"""Drawn images in the place of photographs: road, edge lines and road users as flat shapes.

They test the way of an image from the camera to the policy and back into the scene: the time it
belongs to, the camera's position, the order of colours, the reaction of the picture to where
the policy drives. They are no substitute for a rendered street: a model trained on photographs
sees nothing it knows in them.

  draw()          one image, through any lens; the synthetic dataset uses it for its recordings
  ImageFollower   a policy that drives by these images alone, without boxes and without a route. NuplanFollower
                  does, too, but only knows one camera
  this file as a program: a renderer for AlpaSim that draws, on the CPU, in the place of NuRec
      python stand_in.py --dataset synthetic --port 6001
"""
from __future__ import annotations

import argparse
import dataclasses
import math
import os
import sys
from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cv2                                  # noqa: E402
import numpy as np                          # noqa: E402

from cameras import pixels, rays            # noqa: E402
from frames import Frame, heading, rotation, yaw_of     # noqa: E402
from policies import Policy, follow_path    # noqa: E402
from scenario import AgentBox, Camera       # noqa: E402

SKY, GROUND, ROAD, EDGE, ACTOR = (205, 220, 235), (95, 135, 80), (105, 105, 105), (255, 255, 255), (200, 40, 40)
LINE_M = 0.2                    # width of an edge line
FAR_M = 90.0                    # what is drawn, in metres from the camera
MAPS = ((10.0, 0.01), (40.0, 0.04), (FAR_M, 0.1))       # the road from above: so far to every side, with cells of this size
MARK_EVERY = 5                  # points of an edge line. Dark patches beside the road show how far the vehicle has come
COLOURS = np.array([(0, 0, 0), SKY, GROUND, (70, 106, 60), ROAD, EDGE], np.uint8)
HEIGHT_M = {"person": 1.75}     # of an actor; boxes have none
CAR_HEIGHT_M = 1.5


def draw(camera: Camera, position: Sequence[float], attitude: Sequence[float],
         edges: Optional[Sequence[Sequence[Tuple[float, float]]]], actors: Sequence[AgentBox]) -> np.ndarray:
    """What `camera` shows of a flat world, as an RGB image, from a vehicle with this pose:
    `position` x, y, z and `attitude` as a quaternion x, y, z, w. Without `edges` there is no road.

    Every pixel is asked what it looks at, so any lens and any direction will do."""
    vehicle = rotation(*attitude)
    turn, eye = vehicle @ rotation(*camera.rotation), vehicle @ np.array(camera.position) + np.array(position)
    # Everything in a frame below the camera that points where it looks. There a pixel sees the same place of the road from
    # one image to the next, as long as the camera keeps its height and the vehicle does not pitch or roll.
    course = math.atan2(turn[1, 2], turn[0, 2]) if math.hypot(turn[0, 2], turn[1, 2]) > 1e-3 else 0.0
    ground = Frame((eye[0], eye[1], 0.0), heading(course))
    looks, cells = _looks_at(dataclasses.replace(camera, name="", position=(0.0, 0.0, 0.0), rotation=(0.0, 0.0, 0.0, 1.0)),
                             tuple(np.round(ground.matrix.T @ turn, 5).ravel()), round(float(eye[2]), 4))
    image = COLOURS[_from_above([ground.into(_on_ground(line))[:, :2] for line in map(np.asarray, edges or ())])[cells]]
    for a in actors:
        height = HEIGHT_M.get(a.label, CAR_HEIGHT_M)
        (x, y, _), = ground.into([(a.x, a.y, 0.0)])
        box = Frame((x, y, height / 2), heading(a.yaw - course))
        start, half = box.into([(0.0, 0.0, eye[2])])[0], np.array([a.length, a.width, height]) / 2
        far, reach = np.linalg.norm(start), np.linalg.norm(half)
        # A recorded road user does not react, and may drive through a slower vehicle. While the camera is in it, it is left out.
        if (np.abs(start[:2]) <= half[:2]).all() or far - reach > FAR_M:
            continue
        # Only where the pixels look near it, as every eighth one tells
        near = looks[::8, ::8] @ (-box.matrix @ start / far).astype(np.float32) > math.cos(min(math.pi, math.asin(min(1.0, reach / far)) + 0.1))
        rows, columns = (np.flatnonzero(near.any(axis)) * 8 for axis in (1, 0))
        if not len(rows):
            continue
        window = np.s_[max(0, rows[0] - 8):rows[-1] + 9, max(0, columns[0] - 8):columns[-1] + 9]
        with np.errstate(divide="ignore", invalid="ignore"):
            ways = looks[window] @ box.matrix.astype(np.float32)
            a, b = ((side * half - start).astype(np.float32) / ways for side in (-1, 1))
        enter, leave = np.minimum(a, b).max(-1), np.maximum(a, b).min(-1)
        image[window][(enter < leave) & (enter > 0)] = ACTOR
    return image


@lru_cache(maxsize=8)
def _looks_at(lens: Camera, turn: Tuple[float, ...], height: float) -> Tuple[np.ndarray, np.ndarray]:
    """For every pixel the direction it looks in, and which cell of _from_above() that is. `turn` is the rotation of the
    camera, line by line."""
    looks = (rays(lens) @ np.array(turn).reshape(3, 3).T).astype(np.float32)
    nothing, sky, ground = _starts()[-1] + np.arange(3)
    with np.errstate(divide="ignore", invalid="ignore"):
        x, y = (np.where(looks[..., 2] < 0, looks[..., k] * (height / -looks[..., 2]), np.inf) for k in (0, 1))
    cells = np.where(np.isnan(looks[..., 2]), nothing, np.where(looks[..., 2] < 0, ground, sky)).astype(np.int32)
    for (reach, cell), start in reversed(list(zip(MAPS, _starts()))):
        on, n = (np.abs(x) < reach) & (np.abs(y) < reach), _across(reach, cell)
        row, column = (np.minimum((v[on] + reach) / cell, n - 1).astype(np.int32) for v in (y, x))
        cells[on] = start + row * n + column
    return looks, cells


def _across(reach: float, cell: float) -> int:
    return round(2 * reach / cell)


def _starts() -> np.ndarray:
    """Where each of the MAPS begins in _from_above(), and where the last one ends."""
    return np.cumsum([0, *(_across(*one) ** 2 for one in MAPS)])


def _from_above(lines: Sequence[np.ndarray]) -> np.ndarray:
    """The road around the camera from above, as numbers of COLOURS: the MAPS one after the other, and then one cell each
    for what no lens shows, for the sky and for the ground further away."""
    def strip(left: np.ndarray, right: np.ndarray) -> np.ndarray:
        """The area between two lines with as many points each, piece by piece."""
        return np.stack([left[:-1], left[1:], right[1:], right[:-1]], 1)

    marks, edges = [], []
    for line in lines:
        along = np.gradient(line, axis=0)
        along /= np.linalg.norm(along, axis=1, keepdims=True)
        aside = np.stack([-along[:, 1], along[:, 0]], 1)
        edges.append((strip(line + LINE_M / 2 * aside, line - LINE_M / 2 * aside), 5))
        left, right, metre = (line + 1.5 * aside)[::MARK_EVERY], (line - 1.5 * aside)[::MARK_EVERY], along[::MARK_EVERY]
        marks.append((np.stack([left, left + metre, right + metre, right], 1), 3))
    road = [(strip(*lines), 4)] if len(lines) == 2 and len(lines[0]) == len(lines[1]) else []
    starts = _starts()
    world = np.full(starts[-1] + 3, 2, np.uint8)
    world[-3:-1] = 0, 1
    for (reach, cell), start in zip(MAPS, starts):
        n = _across(reach, cell)
        plan = world[start:start + n * n].reshape(n, n)
        for pieces, what in (*marks, *road, *edges):
            pieces = pieces[np.abs(pieces).max(2).min(1) < 1.5 * reach]
            for corners in np.round(np.clip((pieces + reach) / cell - 0.5, -8000, 16000) * 16).astype(np.int32):
                cv2.fillConvexPoly(plan, corners, what, cv2.LINE_8, 4)
    return world


def _on_ground(line: np.ndarray) -> np.ndarray:
    return np.column_stack([line, np.zeros(len(line))])


class ImageFollower(Policy):
    """Keeps its distance to the right edge line and stops for red shapes, all read from one image.

    It only understands images of draw(). It exists because a policy that sees nothing cannot
    drive through a bend: when this one does, images reach a policy at the right time and in the
    right colours, and show the road from where the vehicle is. Which place on the road a pixel
    shows, it works out from the calibration of the camera."""
    name = "image_follower"
    needs_sensors = True
    FROM_EDGE_M = 2.5               # lane middle to edge line, as in synthetic.py
    AHEAD_M = np.arange(4.0, 39.0, 2.0)         # where it looks for the line, in metres ahead of the camera
    ASIDE_M = np.arange(20.0, -20.0, -0.02)     # and to its left

    def plan(self, obs):
        if obs.sensors is None or not obs.cameras:
            raise ValueError(f"{self.name} needs a camera and its calibration")
        camera = next(iter(obs.cameras.values()))
        found = obs.sensors.frames(camera.name, [obs.t0_us])
        if len(found) == 0:
            raise ValueError(f"no image of {camera.name} at {obs.t0_us}")
        image = np.asarray(found[-1])
        path = self._lane(image, camera)
        # A road user right ahead hides the line. Then it stops on a straight way.
        gap = self._gap(image, camera, path or [(0.0, 0.0), (FAR_M, 0.0)])
        if not path and gap is None:
            raise ValueError("no edge line in the image")
        path = path or [(0.0, 0.0), (FAR_M, 0.0)]
        e = obs.ego_state
        speed = math.hypot(e.vx, e.vy)
        front = obs.ego_center + obs.ego_length / 2
        # A gap measured once has no speed: a standing obstacle is the safe assumption.
        return follow_path(path, speed, obs.n_steps, obs.dt_s, max(speed, 8.0),
                           lambda t, along, going: None if gap is None else (gap - front - along, 0.0))

    @staticmethod
    def _at(image: np.ndarray, camera: Camera, x: np.ndarray, y: np.ndarray) -> np.ndarray:
        """The colours of the road at places in the vehicle's frame, and black where the image does not show it."""
        ways = (np.stack([x, y, np.zeros_like(x)], -1) - camera.position) @ rotation(*camera.rotation)
        at = np.clip(np.nan_to_num(pixels(camera, ways), nan=-9.0), -9.0, 30000.0).astype(np.float32)
        return cv2.remap(image, at, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT).astype(int)

    def _lane(self, image: np.ndarray, camera: Camera) -> List[Tuple[float, float]]:
        """The middle of the lane in the vehicle frame, from the right edge line. The line is the
        last white, from the left, that has road to its left. Empty if there is none. It ends where the
        next piece is so far aside that it belongs to the other line."""
        x, y = np.meshgrid(self.AHEAD_M + camera.position[0], self.ASIDE_M + camera.position[1], indexing="ij")
        seen, edge = self._at(image, camera, x, y), []
        # The border of the line is where the colour is halfway. The sky is bluer than anything in between.
        white, grey = (seen > 180).all(-1) & (seen[..., 2] < seen[..., 0] + 15), np.abs(seen - np.array(ROAD)).max(-1) < 12
        for k in range(len(x)):
            cells = np.flatnonzero(white[k])
            groups = np.split(cells, np.flatnonzero(np.diff(cells) > 10) + 1) if len(cells) else []
            groups = [g for g in groups if grey[k, max(0, g[0] - 20):g[0]].any()]
            if groups:
                edge.append((x[k, 0], y[k, groups[-1]].mean()))
                if len(edge) > 1 and abs(edge[-1][1] - edge[-2][1]) > 3 * (edge[-1][0] - edge[-2][0]):
                    edge.pop()
                    break
        if len(edge) < 3:
            return []
        points = np.array(edge)
        along = np.gradient(points, axis=0)
        aside = np.stack([-along[:, 1], along[:, 0]], 1) / np.linalg.norm(along, axis=1, keepdims=True)
        return [(0.0, 0.0), *map(tuple, points + self.FROM_EDGE_M * aside)]

    def _gap(self, image: np.ndarray, camera: Camera, path: List[Tuple[float, float]]) -> Optional[float]:
        """How far ahead of the rear axle the closest red shape in the lane begins."""
        ahead = np.arange(0.5, FAR_M, 0.1) + camera.position[0]
        x, y = np.meshgrid(ahead, np.arange(-1.4, 1.41, 0.1), indexing="ij")
        seen = self._at(image, camera, x, y + np.interp(x, *np.array(path).T))
        red = ((seen[..., 0] > 150) & (seen[..., 1] < 90) & (seen[..., 2] < 90)).any(1)
        return float(ahead[np.argmax(red)]) if red.any() else None


class NuplanFollower(ImageFollower):
    """The same, with a camera that it cannot get away from: it takes every image for one of nuPlan's front camera, as a
    network does that was trained with it. It only drives right if it really gets what that camera would show (cameras.py)."""
    name = "image_follower_nuplan"

    def __init__(self):
        import registry

        self.camera = registry.camera_set("nuplan")["cam_f0"]

    def plan(self, obs):
        return super().plan(dataclasses.replace(obs, cameras={self.camera.name: self.camera}))


# ── the renderer ─────────────────────────────────────────────────────────────────────────

def renderer(adapter, cameras: Optional[Dict[str, Camera]] = None):
    """Answers AlpaSim's SensorsimService with drawings of the clips of `adapter`. The road is the one
    of the clip; where everybody is, AlpaSim says with every request. The vehicle has the cameras of the clip, or `cameras`."""
    import provenance
    import protocol as wire
    from alpasim_scene import placement

    @lru_cache(maxsize=512)
    def scene(clip_id: str):
        sc = adapter.load(clip_id)
        if sc is None:
            raise LookupError(f"{adapter.name} has no clip {clip_id!r}")
        at = placement(sc)
        edges = [[(x - at.x, y - at.y) for x, y in line] for line in sc.road_edges or ()]
        return cameras or sc.cameras, edges, {track: boxes[-1] for track, boxes in sc.agents.items()}

    class Renderer(wire.sensors_grpc.SensorsimServiceServicer):
        def get_version(self, request, context):
            return wire.common.VersionId(version_id="stand_in", git_hash=provenance.file_hash(__file__)[:12])

        def get_available_scenes(self, request, context):
            return wire.common.AvailableScenesReturn(scene_ids=adapter.list_clips())

        def get_available_ego_masks(self, request, context):
            return wire.sensors.AvailableEgoMasksReturn()

        def get_available_cameras(self, request, context):
            return wire.sensors.AvailableCamerasReturn(
                available_cameras=[wire.camera_message(c) for c in scene(request.scene_id)[0].values()])

        def render_rgb(self, request, context):
            _, edges, boxes = scene(request.scene_id)
            # The request gives the pose of the camera, not of the vehicle that carries it.
            camera = wire.camera_of(wire.sensors.AvailableCamerasReturn.AvailableCamera(
                intrinsics=request.camera_intrinsics, rig_to_camera=wire.pose((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 1.0))))
            sx, sy = request.resolution_w / camera.width, request.resolution_h / camera.height
            camera = dataclasses.replace(camera, width=request.resolution_w, height=request.resolution_h, fx=sx * camera.fx,
                                         fy=sy * camera.fy, cx=sx * camera.cx, cy=sy * camera.cy)
            others = []
            for o in request.dynamic_objects:
                where = o.pose_pair.end_pose
                others.append(dataclasses.replace(boxes[o.track_id], x=where.vec.x, y=where.vec.y,
                                                  yaw=yaw_of(wire.attitude_of(where))))
            eye = request.sensor_pose.end_pose
            image = draw(camera, wire.position_of(eye), wire.attitude_of(eye), edges, others)
            kind = ".jpg" if request.image_format == wire.sensors.ImageFormat.JPEG else ".png"
            _, data = cv2.imencode(kind, image[:, :, ::-1])
            return wire.sensors.RGBRenderReturn(image_bytes=data.tobytes())

    return Renderer()


def main():
    from concurrent import futures

    import grpc

    import protocol as wire
    import registry
    from adapters import get_adapter

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default="synthetic", help="name of an adapter whose clips have a camera")
    ap.add_argument("--camera-set", help="give the vehicle these cameras of registry/cameras/, not those of the clip")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=0, help="0 takes a free one")
    ap.add_argument("--address-file", help="write host:port here once it answers")
    ap.add_argument("--parent", type=int, help="stop when the parent is no longer the process with this id")
    a = ap.parse_args()
    cameras = registry.camera_set(a.camera_set) if a.camera_set else None
    server = grpc.server(futures.ThreadPoolExecutor(8), options=wire.OPTIONS)
    wire.sensors_grpc.add_SensorsimServiceServicer_to_server(renderer(get_adapter(a.dataset), cameras), server)
    address = f"{a.host}:{server.add_insecure_port(f'{a.host}:{a.port}')}"
    server.start()
    print(f"images of {a.dataset} are drawn at {address}", flush=True)
    wire.stay(server, address, a.address_file, a.parent)


if __name__ == "__main__":
    main()
